"""
🔎 Downloads browser for gsbot2: filters, 🌱 Seeding view and ⚡ force start
=================================================================
Lives under the ⬇️ Downloads screen (callback prefix "dv:", routed by
downloads_view.handle_callback). Unlike 🟢 Running / 📚 Past, which only show
the bot's qBit category, this view lists *every* torrent in qBittorrent and
lets you narrow it down with chips:

  📊 Status   all · downloading · seeding · stalled · queued · paused ·
              forced · completed · errored
  🤖 Source   all · tg-bot (bot category or the bot's tag) · other
  🏷 Tag      any · untagged · any tag present in qBittorrent
  ↕️ Sort     newest · speed · progress · ratio · size · name

Tap a #number to open a torrent card with ⚡ Force start / ▶️ Resume /
⏸ Pause / 🔁 Recheck / 📣 Reannounce / 🗑 Delete. ⚡ Force all applies to
everything the current filter matches.

Callback data:
  dv:br:<page>           browse list with the current filter
  dv:sd                  🌱 Seeding preset (status = seeding, sort = speed)
  dv:fq                  ⚡ preset: queued → stalled → downloading, to force start
  dv:fl:m:<st|src|tg|cat|so> open a chooser
  dv:fl:<st|src|so>:<k>  set a filter value
  dv:fl:cat:<i|all>      toggle category (index / all)
  dv:fl:tg:<i|-|u>       set tag (index / any / untagged)
  dv:fl:rs               reset filters
  dv:it:<h16>            torrent card
  dv:ac:<h16>:<op>       fs force on · nf force off · go resume · pz pause ·
                         rc recheck · ra reannounce
  dv:fa:<1|0>            force start / stop forcing everything shown
"""

from __future__ import annotations

import asyncio
import html
import json
import os
import time
from pathlib import Path
from datetime import datetime

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

import torrent2 as torrent

PAGE_SIZE = max(3, int((os.environ.get("DOWNLOADS_BROWSE_PAGE_SIZE") or "8").strip() or 8))
TAGS_MAX = 16

# ---- qBittorrent state groups (v4 "paused*" and v5 "stopped*" names) ----
DL_STATES = {"downloading", "forcedDL", "metaDL", "forcedMetaDL", "allocating",
             "checkingDL", "checkingResumeData", "moving"}
SEED_STATES = {"uploading", "stalledUP", "forcedUP", "queuedUP", "checkingUP"}
STALL_STATES = {"stalledDL"}   # metaDL = fetching metadata, counted as downloading
QUEUE_STATES = {"queuedDL", "queuedUP"}
PAUSE_STATES = {"pausedDL", "stoppedDL", "pausedUP", "stoppedUP"}
FORCED_STATES = {"forcedDL", "forcedUP", "forcedMetaDL"}
ERROR_STATES = {"error", "missingFiles"}

STATUS = [  # key, label
    ("all", "📋 All"),
    ("dl", "⬇️ Downloading"),
    ("seed", "🌱 Seeding"),
    ("stall", "🟡 Stalled"),
    ("queue", "⏳ Queued"),
    ("paused", "⏸ Paused"),
    ("forced", "⚡ Forced"),
    ("done", "✅ Completed"),
    ("err", "🔴 Errored"),
]
SOURCES = [("all", "🌐 All sources"), ("bot", "🤖 tg-bot"), ("other", "👤 Other"),
           ("pt", "🔐 PrivTracker")]
SORTS = [("new", "🆕 Newest"), ("speed", "🚀 Speed"), ("prog", "📈 Progress"),
         ("ratio", "⚖️ Ratio"), ("size", "💾 Size"), ("name", "🔤 Name")]
# "tg-bot" is a virtual category covering the bot's qBittorrent category or tag.
# Sources for 🟢 Running / 📚 Past (and their 🔀 Sources chooser). Matched by
# qBittorrent category; a category that merely contains "sonarr"/"radarr" counts too.
def _cat_set(name: str, default: str) -> set[str]:
    return {c.strip().casefold() for c in (os.environ.get(name, default) or "").split(",") if c.strip()}


SONARR_CATEGORIES = _cat_set("DOWNLOADS_SONARR_CATEGORIES", "tv-sonarr,sonarr")
RADARR_CATEGORIES = _cat_set("DOWNLOADS_RADARR_CATEGORIES", "radarr")
# "pt" isn't a fourth app: it adds PrivTracker torrents from any app (pick 1️⃣ Only for just those).
VIEW_SOURCES = [("bot", "🤖 Bot"), ("sonarr", "📺 Sonarr"), ("radarr", "🎬 Radarr"), ("other", "👤 Other"),
                ("pt", "🔐 PrivTracker")]
VIEW_SOURCE_KEYS = [k for k, _ in VIEW_SOURCES]
DEFAULT_VIEW_SOURCES = ["bot", "sonarr", "radarr"]
DEFAULT_FILTER = {"st": "all", "src": "all", "cats": ["tg-bot", "radarr", "tv-sonarr"],
                  "tag": "", "so": "new", "vsrc": list(DEFAULT_VIEW_SOURCES)}
_UNTAGGED = "\x00untagged"


def _label(options: list[tuple[str, str]], key: str) -> str:
    return dict(options).get(key, key)


# =============================================================
# classification (pure: unit-tested)
# =============================================================
def tags_of(t: dict) -> list[str]:
    return [x.strip() for x in (t.get("tags") or "").split(",") if x.strip()]


def category_of(t: dict) -> str:
    return (t.get("category") or "").strip()


def is_bot(t: dict) -> bool:
    """Added by this bot: in the bot's category, or carrying the bot's tag."""
    cat = (t.get("category") or "").strip()
    if torrent.QBIT_CATEGORY and cat == torrent.QBIT_CATEGORY:
        return True
    if t.get("_where") == "seedbox" and cat.startswith("sb-"):   # /dl with QBIT_SEEDBOX=on
        return True
    bot_tag = getattr(torrent, "QBIT_TAG", "")
    return bool(bot_tag) and bot_tag in tags_of(t)


def source_of(t: dict) -> str:
    """Where a torrent came from: bot · sonarr · radarr · other."""
    if is_bot(t):
        return "bot"
    cat = category_of(t).casefold()
    if cat in SONARR_CATEGORIES or "sonarr" in cat:
        return "sonarr"
    if cat in RADARR_CATEGORIES or "radarr" in cat:
        return "radarr"
    return "other"


def clean_sources(value) -> list[str]:
    """A valid, ordered source list; the default for anything unusable or empty."""
    if not isinstance(value, (list, tuple, set)):
        return list(DEFAULT_VIEW_SOURCES)
    picked = [k for k in VIEW_SOURCE_KEYS if k in value]
    return picked or list(DEFAULT_VIEW_SOURCES)


def filter_sources(items: list[dict], sources=None) -> list[dict]:
    wanted = set(clean_sources(sources if sources is not None else DEFAULT_VIEW_SOURCES))
    pt = "pt" in wanted
    return [t for t in items if source_of(t) in wanted or (pt and torrent.is_privtracker(t))]


def source_counts(items: list[dict]) -> dict[str, int]:
    """How many torrents each 🔀 Sources choice covers (PrivTracker overlaps the apps)."""
    counts = {k: 0 for k in VIEW_SOURCE_KEYS}
    for t in items:
        counts[source_of(t)] += 1
        if torrent.is_privtracker(t):
            counts["pt"] += 1
    return counts


def sources_label(sources) -> str:
    sel = clean_sources(sources)
    if sel == VIEW_SOURCE_KEYS:
        return "All + other"
    if sel == DEFAULT_VIEW_SOURCES:
        return "All"
    names = dict(VIEW_SOURCES)
    return " + ".join(names[k].split(" ", 1)[1] for k in sel)


def _fresh_filter() -> dict:
    return {k: (list(v) if isinstance(v, list) else v) for k, v in DEFAULT_FILTER.items()}


def _complete(t: dict) -> bool:
    return float(t.get("progress") or 0) >= 1.0


def matches_status(t: dict, st: str) -> bool:
    s = t.get("state") or ""
    if st == "all":
        return True
    if st == "dl":
        return not _complete(t) and s in DL_STATES
    if st == "seed":
        return s in SEED_STATES
    if st == "stall":
        return s in STALL_STATES
    if st == "queue":
        return s in QUEUE_STATES
    if st == "paused":
        return s in PAUSE_STATES
    if st == "forced":
        return s in FORCED_STATES
    if st == "done":
        return _complete(t)
    if st == "err":
        return s in ERROR_STATES
    return True


def matches(t: dict, f: dict) -> bool:
    if not matches_status(t, f.get("st", "all")):
        return False
    src = f.get("src", "all")
    if src == "bot" and not is_bot(t):
        return False
    if src == "other" and is_bot(t):
        return False
    if src == "pt" and not torrent.is_privtracker(t):
        return False
    cats = f.get("cats")
    if cats is not None and src != "pt":   # PrivTracker: every one, whatever its category
        category = category_of(t)
        if not cats or not any((selected == "tg-bot" and is_bot(t)) or
                               (selected != "tg-bot" and category.casefold() == selected.casefold())
                               for selected in cats):
            return False
    tag = f.get("tag") or ""
    if tag == _UNTAGGED:
        return not tags_of(t)
    if tag and tag not in tags_of(t):
        return False
    return True


def sort_items(items: list[dict], so: str) -> list[dict]:
    keys = {
        "new": lambda t: -int(t.get("added_on") or 0),
        "speed": lambda t: -(int(t.get("dlspeed") or 0) + int(t.get("upspeed") or 0)),
        "prog": lambda t: -float(t.get("progress") or 0),
        "ratio": lambda t: -float(t.get("ratio") or 0),
        "size": lambda t: -int(t.get("size") or t.get("total_size") or 0),
        "name": lambda t: (t.get("name") or "").lower(),
    }
    return sorted(items, key=keys.get(so, keys["new"]))


def apply_filter(items: list[dict], f: dict) -> list[dict]:
    return sort_items([t for t in items if matches(t, f)], f.get("so", "new"))


def status_counts(items: list[dict], f: dict) -> dict[str, int]:
    """Per-status counts, with the source/tag filters still applied."""
    rest = dict(f, st="all")
    base = [t for t in items if matches(t, rest)]
    return {k: sum(1 for t in base if matches_status(t, k)) for k, _ in STATUS}


def tag_counts(items: list[dict]) -> list[tuple[str, int]]:
    c: dict[str, int] = {}
    for t in items:
        for tag in tags_of(t):
            c[tag] = c.get(tag, 0) + 1
    return sorted(c.items(), key=lambda kv: (-kv[1], kv[0].lower()))


# =============================================================
# formatting helpers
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
        return f"{m}m"
    h, m = divmod(m, 60)
    if h < 24:
        return f"{h}h {m:02d}m"
    d, h = divmod(h, 24)
    return f"{d}d {h}h"


def _bar(pct: float, width: int = 10) -> str:
    pct = max(0.0, min(100.0, pct))
    filled = int(round(width * pct / 100))
    return "█" * filled + "░" * (width - filled)


def state_icon(t: dict) -> str:
    s = t.get("state") or ""
    if s in ERROR_STATES:
        return "🔴"
    if s in FORCED_STATES:
        return "⚡"
    if s in PAUSE_STATES:
        return "⏸"
    if s in QUEUE_STATES:
        return "⏳"
    if s in SEED_STATES:
        return "🌱"
    if s in STALL_STATES:
        return "🟡"
    if _complete(t):
        return "✅"
    return "⬇️"


def state_label(s: str) -> str:
    return {
        "downloading": "downloading", "forcedDL": "force downloading",
        "metaDL": "fetching metadata", "forcedMetaDL": "fetching metadata (forced)",
        "allocating": "allocating space", "checkingDL": "checking", "checkingUP": "checking",
        "checkingResumeData": "checking", "moving": "moving",
        "stalledDL": "stalled (no peers)", "queuedDL": "queued", "queuedUP": "queued to seed",
        "pausedDL": "paused", "stoppedDL": "stopped", "pausedUP": "completed (paused)",
        "stoppedUP": "completed (stopped)", "uploading": "seeding", "stalledUP": "seeding (idle)",
        "forcedUP": "force seeding", "error": "error", "missingFiles": "missing files",
    }.get(s, s or "unknown")


def _badges(t: dict) -> str:
    """Compact, consistently formatted source/category/tag badges."""
    bits = []
    if torrent.is_privtracker(t):
        bits.append("🔐 <b><u>PrivTracker</u></b>")
    if t.get("_where") == "seedbox":
        bits.append("☁️ <code>seedbox, can't reach it</code>" if t.get("_sb_offline")
                    else "☁️ <code>seedbox</code>")
    if is_bot(t):
        bits.append("🤖 <code>tg-bot</code>")
    cat = category_of(t)
    if cat and cat != (torrent.QBIT_CATEGORY or "").strip():
        bits.append(f"📁 <code>{html.escape(cat[:24])}</code>")
    tags = [x for x in tags_of(t) if x != getattr(torrent, "QBIT_TAG", "")]
    bits.extend(f"🏷 <code>{html.escape(tag[:24])}</code>" for tag in tags[:4])
    if len(tags) > 4:
        bits.append(f"<i>+{len(tags) - 4} tags</i>")
    return "  ".join(bits)


def status_badge(t: dict) -> str:
    """A readable status pill, separate from the torrent name."""
    state = t.get("state") or ""
    if state in ERROR_STATES:
        return f"🔴 <code>{'ERROR' if state == 'error' else 'MISSING FILES'}</code>"
    if state in FORCED_STATES:
        return f"⚡ <code>{html.escape(state_label(state).upper())}</code>"
    if state in PAUSE_STATES:
        return "⏸ <code>COMPLETED · PAUSED</code>" if _complete(t) else "⏸ <code>PAUSED</code>"
    if state in QUEUE_STATES:
        label = "QUEUED TO SEED" if state == "queuedUP" else "QUEUED"
        return f"⏳ <code>{label}</code>"
    if state in SEED_STATES:
        return "🌱 <code>SEEDING</code>"
    if state in STALL_STATES:
        return "🟡 <code>STALLED</code>"
    if _complete(t):
        return "✅ <code>COMPLETED</code>"
    return f"⬇️ <code>{html.escape(state_label(state).upper())}</code>"


def item_lines(n: int, t: dict) -> list[str]:
    s = t.get("state") or ""
    pct = float(t.get("progress") or 0) * 100
    size = int(t.get("size") or t.get("total_size") or 0)
    name = html.escape((t.get("name") or "?")[:64])
    out = [f"<b>{n}.</b> {state_icon(t)} <b>{name}</b>", "    " + status_badge(t)]
    if _complete(t):
        ratio = float(t.get("ratio") or 0)
        detail = f"💾 {_hb(size)} · ⚖️ {ratio:.2f}"
        if s in SEED_STATES:
            # total sent, not the speed: the list isn't live, so a speed would read stale
            detail += f" · 📤 {_hb(t.get('uploaded') or 0)} sent · 👥 {int(t.get('num_leechs') or 0)}"
            st = int(t.get("seeding_time") or 0)
            if st > 0:
                detail += f" · 🕒 {_dur(st)}"
        else:
            detail += f" · <i>{html.escape(state_label(s))}</i>"
    else:
        detail = f"<code>{_bar(pct)}</code> {pct:.0f}% of {_hb(size)}"
        if s in DL_STATES:
            eta = t.get("eta")
            detail += f" · ⬇️ {_hb(t.get('dlspeed') or 0)}/s · ⏳ {_dur(int(eta if eta is not None else -1))}"
        else:
            detail += f" · <i>{html.escape(state_label(s))}</i>"
    out.append("    " + detail)
    b = _badges(t)
    if b:
        out.append("    " + b)
    return out


# =============================================================
# rendering
# =============================================================
def _filter_line(f: dict) -> str:
    tag = f.get("tag") or ""
    tag_txt = "untagged" if tag == _UNTAGGED else (html.escape(tag) if tag else "any")
    cats = f.get("cats")
    cat_txt = ", ".join(html.escape(c) for c in cats) if cats else ("none" if cats == [] else "all")
    return (f"📊 <b>{_label(STATUS, f['st'])}</b> · {_label(SOURCES, f['src'])} · "
            f"📁 <b>{cat_txt}</b> · 🏷 {tag_txt} · ↕️ {_label(SORTS, f['so'])}")


def render_browse(items: list[dict], f: dict, page: int) -> tuple[str, list[dict], int, int]:
    shown = apply_filter(items, f)
    total_pages = max(1, (len(shown) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    chunk = shown[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
    seeding = f["st"] == "seed"
    title = "🌱 <b>Seeding</b>" if seeding else "🔎 <b>Downloads · filter</b>"
    lines = [f"{title} · <i>{datetime.now().strftime('%H:%M:%S')}</i>", _filter_line(f)]
    up = sum(int(t.get("upspeed") or 0) for t in shown)
    dl = sum(int(t.get("dlspeed") or 0) for t in shown)
    if seeding and shown:
        uploaded = sum(int(t.get("uploaded") or 0) for t in shown)
        avg = sum(float(t.get("ratio") or 0) for t in shown) / len(shown)
        lines.append(f"Σ 📤 <b>{_hb(uploaded)}</b> sent · {len(shown)} torrent(s) · ⚖️ avg {avg:.2f}")
    else:
        lines.append(f"<b>{len(shown)}</b> of {len(items)} torrent(s) · ⬇️ {_hb(dl)}/s · ⬆️ {_hb(up)}/s")
    if total_pages > 1:
        lines[-1] += f" · page {page + 1}/{total_pages}"
    if not shown:
        lines += ["", "🤷 <i>Nothing matches this filter.</i> Tap a chip below to widen it, "
                      "or ♻️ Reset."]
    for n, t in enumerate(chunk, page * PAGE_SIZE + 1):
        lines.append("")
        lines += item_lines(n, t)
    if chunk:
        lines += ["", "<i>Tap a # to open it: ⚡ force start, pause, resume, delete…</i>"]
    text = "\n".join(lines)
    return (text[:4000] + "\n…") if len(text) > 4000 else text, chunk, page, total_pages


def _nav_row() -> list[InlineKeyboardButton]:
    return [InlineKeyboardButton("⬅️ Back", callback_data="nav:back"),
            InlineKeyboardButton("🏠 Menu", callback_data="nav:home")]


def _tabs(active: str) -> list[InlineKeyboardButton]:
    def tab(key, label, data):
        return InlineKeyboardButton(label + (" ✓" if key == active else ""), callback_data=data)
    return [tab("run", "🟢 Running", "dv:run"), tab("seed", "🌱 Seeding", "dv:sd"),
            tab("past", "📚 Past", "dv:past:0"), tab("br", "🔎 Filter", "dv:br:0")]


def browse_keyboard(f: dict, chunk: list[dict], shown: list[dict], page: int,
                    total_pages: int) -> InlineKeyboardMarkup:
    rows = [_tabs("seed" if f["st"] == "seed" else "br")]
    tag = f.get("tag") or ""
    tag_txt = "untagged" if tag == _UNTAGGED else (tag[:14] if tag else "any")
    cats = f.get("cats")
    cat_txt = ", ".join(cats) if cats else ("none" if cats == [] else "all categories")
    if len(cat_txt) > 22:
        cat_txt = f"{len(cats)} selected"
    rows.append([InlineKeyboardButton(f"📊 {_label(STATUS, f['st'])} ▾", callback_data="dv:fl:m:st"),
                 InlineKeyboardButton(f"{_label(SOURCES, f['src'])} ▾", callback_data="dv:fl:m:src")])
    rows.append([InlineKeyboardButton(f"📁 {cat_txt} ▾", callback_data="dv:fl:m:cat"),
                 InlineKeyboardButton(f"🏷 {tag_txt} ▾", callback_data="dv:fl:m:tg")])
    rows.append([InlineKeyboardButton(f"↕️ {_label(SORTS, f['so'])} ▾", callback_data="dv:fl:m:so")])
    row = []
    for n, t in enumerate(chunk, page * PAGE_SIZE + 1):
        row.append(InlineKeyboardButton(f"{state_icon(t)} #{n}", callback_data=f"dv:it:{t['hash'][:16]}"))
        if len(row) == 4:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀️ Prev", callback_data=f"dv:br:{page - 1}"))
    if page < total_pages - 1:
        nav.append(InlineKeyboardButton("▶️ Next", callback_data=f"dv:br:{page + 1}"))
    if nav:
        rows.append(nav)
    bulk = []
    if any((t.get("state") or "") not in FORCED_STATES for t in shown):
        bulk.append(InlineKeyboardButton(f"⚡ Force all {len(shown)}", callback_data="dv:fa:1"))
    if any((t.get("state") or "") in FORCED_STATES for t in shown):
        bulk.append(InlineKeyboardButton("🚫 Unforce all", callback_data="dv:fa:0"))
    if bulk:
        rows.append(bulk)
    rows.append([InlineKeyboardButton("♻️ Reset", callback_data="dv:fl:rs"),
                 InlineKeyboardButton("🔄 Refresh", callback_data=f"dv:br:{page}")])
    rows.append(_nav_row())
    return InlineKeyboardMarkup(rows)


def chooser(which: str, items: list[dict], f: dict, tags: list[tuple[str, int]]) -> tuple[str, InlineKeyboardMarkup]:
    rows, row = [], []

    def add(label, data, on):
        nonlocal row
        row.append(InlineKeyboardButton(("● " if on else "") + label, callback_data=data))
        if len(row) == 2:
            rows.append(row)
            row = []

    if which == "st":
        title = "📊 <b>Filter by status</b>\n<i>Counts use your current source and tag filters.</i>"
        counts = status_counts(items, f)
        for k, label in STATUS:
            add(f"{label} ({counts.get(k, 0)})", f"dv:fl:st:{k}", f["st"] == k)
    elif which == "src":
        title = ("🤖 <b>Filter by source</b>\n<i>tg-bot = added by this bot: category "
                 f"<code>{html.escape(torrent.QBIT_CATEGORY or '-')}</code>"
                 + (f" or tag <code>{html.escape(torrent.QBIT_TAG)}</code>" if getattr(torrent, "QBIT_TAG", "") else "")
                 + ".</i>")
        for k, label in SOURCES:
            n = (len(items) if k == "all" else sum(1 for t in items if torrent.is_privtracker(t))
                 if k == "pt" else sum(1 for t in items if is_bot(t) == (k == "bot")))
            add(f"{label} ({n})", f"dv:fl:src:{k}", f["src"] == k)
    elif which == "cat":
        title = ("📁 <b>Filter by category</b>\n"
                 "<i>Multiple categories can be selected. Default: tg-bot, radarr and tv-sonarr.</i>")
        selected = f.get("cats")
        add(f"All categories ({len(items)})", "dv:fl:cat:all", selected is None)
        for i, (category, count) in enumerate(category_options(items)):
            add(f"{category} ({count})", f"dv:fl:cat:{i}",
                selected is not None and category in selected)
    elif which == "tg":
        title = "🏷 <b>Filter by tag</b>"
        add(f"Any tag ({len(items)})", "dv:fl:tg:-", not f.get("tag"))
        add(f"Untagged ({sum(1 for t in items if not tags_of(t))})", "dv:fl:tg:u", f.get("tag") == _UNTAGGED)
        for i, (tag, n) in enumerate(tags[:TAGS_MAX]):
            icon = "🤖" if tag == getattr(torrent, "QBIT_TAG", "") else "🏷"
            add(f"{icon} {tag[:18]} ({n})", f"dv:fl:tg:{i}", f.get("tag") == tag)
        if not tags:
            title += "\n<i>No torrent has a tag yet.</i>"
    else:
        title = "↕️ <b>Sort by</b>"
        for k, label in SORTS:
            add(label, f"dv:fl:so:{k}", f["so"] == k)
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton("↩️ Back to list", callback_data="dv:br:0")])
    return title, InlineKeyboardMarkup(rows)


def render_item(t: dict) -> str:
    s = t.get("state") or ""
    pct = float(t.get("progress") or 0) * 100
    size = int(t.get("size") or t.get("total_size") or 0)
    lines = [f"{state_icon(t)} <b>{html.escape((t.get('name') or '?')[:120])}</b>",
             f"<i>{html.escape(state_label(s))}</i>", "",
             f"<code>{_bar(pct, 16)}</code> <b>{pct:.1f}%</b>",
             f"💾 {_hb(t.get('completed') or t.get('downloaded') or 0)} / {_hb(size)}",
             f"⬇️ {_hb(t.get('dlspeed') or 0)}/s · ⬆️ {_hb(t.get('upspeed') or 0)}/s"
             + ("" if _complete(t) else f" · ⏳ {_dur(int(t.get('eta') if t.get('eta') is not None else -1))}"),
             f"⚖️ ratio {float(t.get('ratio') or 0):.2f} · 📤 {_hb(t.get('uploaded') or 0)} uploaded",
             f"🌱 {int(t.get('num_seeds') or 0)} seeds ({int(t.get('num_complete') or 0)}) · "
             f"👥 {int(t.get('num_leechs') or 0)} peers ({int(t.get('num_incomplete') or 0)})"]
    if int(t.get("seeding_time") or 0) > 0:
        lines.append(f"🕒 seeding for {_dur(int(t['seeding_time']))}")
    for key, label in (("added_on", "📅 added"), ("completion_on", "🏁 finished")):
        ts = int(t.get(key) or 0)
        if ts > 0:
            lines.append(f"{label} {datetime.fromtimestamp(ts).strftime('%Y-%m-%d %H:%M')}")
    b = _badges(t)
    if b:
        lines.append(b)
    path = t.get("content_path") or t.get("save_path") or ""
    local = t.get("_local_path") or ""
    if path and path != local:
        lines.append(f"📁 <code>{html.escape(path[:100])}</code>")
    if local:   # a seedbox torrent the seedbox sync already copied to the Pi
        lines.append(f"📂 On the Pi: <code>{html.escape(local[:100])}</code>")
    if t.get("_sb_offline"):
        lines += ["", f"<i>{html.escape(torrent.SEEDBOX_OFFLINE_NOTE)}</i>"]
    return "\n".join(lines)


def item_keyboard(t: dict) -> InlineKeyboardMarkup:
    h = t["hash"][:16]
    s = t.get("state") or ""
    row1 = [InlineKeyboardButton("🚫 Stop forcing", callback_data=f"dv:ac:{h}:nf") if s in FORCED_STATES
            else InlineKeyboardButton("⚡ Force start", callback_data=f"dv:ac:{h}:fs")]
    row1.append(InlineKeyboardButton("▶️ Resume", callback_data=f"dv:ac:{h}:go") if s in PAUSE_STATES
                else InlineKeyboardButton("⏸ Pause", callback_data=f"dv:ac:{h}:pz"))
    return InlineKeyboardMarkup([
        row1,
        [InlineKeyboardButton("🔁 Recheck", callback_data=f"dv:ac:{h}:rc"),
         InlineKeyboardButton("📣 Reannounce", callback_data=f"dv:ac:{h}:ra"),
         InlineKeyboardButton("🗑 Delete", callback_data=f"dv:delc:{h}")],
        [InlineKeyboardButton("↩️ Back to list", callback_data="dv:br:0"),
         InlineKeyboardButton("🔄 Refresh", callback_data=f"dv:it:{h}")],
        _nav_row(),
    ])


# =============================================================
# qBittorrent actions (v4 and v5 endpoint names)
# =============================================================
def _post(qb, paths: tuple[str, ...], form: dict) -> None:
    last = None
    for p in paths:
        try:
            qb._call(p, form)
            return
        except torrent.QbitError as e:
            last = e
            if "HTTP 404" not in str(e):
                raise
    raise last  # type: ignore[misc]


def run_action(hashes: list[str], op: str) -> None:
    qb = torrent.qbit_routed()
    hs = {"hashes": "|".join(hashes)}
    if op == "fs":
        # Forcing a paused torrent needs it started too (qBit keeps it stopped otherwise).
        _post(qb, ("/api/v2/torrents/start", "/api/v2/torrents/resume"), hs)
        _post(qb, ("/api/v2/torrents/setForceStart",), dict(hs, value="true"))
    elif op == "nf":
        _post(qb, ("/api/v2/torrents/setForceStart",), dict(hs, value="false"))
    elif op == "go":
        _post(qb, ("/api/v2/torrents/start", "/api/v2/torrents/resume"), hs)
    elif op == "pz":
        _post(qb, ("/api/v2/torrents/stop", "/api/v2/torrents/pause"), hs)
    elif op == "rc":
        _post(qb, ("/api/v2/torrents/recheck",), hs)
    elif op == "ra":
        _post(qb, ("/api/v2/torrents/reannounce",), hs)
    else:
        raise ValueError(op)


_OP_DONE = {"fs": "⚡ Force started", "nf": "🚫 Stopped forcing", "go": "▶️ Resumed",
            "pz": "⏸ Paused", "rc": "🔁 Recheck started for", "ra": "📣 Reannounced"}


# =============================================================
# handlers (called from downloads_view.handle_callback)
# =============================================================
def category_options(items: list[dict]) -> list[tuple[str, int]]:
    """Selectable qBittorrent categories; tg-bot is a stable virtual source."""
    counts: dict[str, int] = {"tg-bot": sum(1 for t in items if is_bot(t))}
    bot_category = (torrent.QBIT_CATEGORY or "").strip()
    for item in items:
        category = category_of(item)
        if category and category != bot_category:
            counts[category] = counts.get(category, 0) + 1
    return sorted(counts.items(), key=lambda pair: (pair[0] != "tg-bot", pair[0].lower()))


def _filter_store_path() -> Path:
    state_home = Path(os.environ.get("XDG_STATE_HOME") or (Path.home() / ".local" / "state"))
    return state_home / "gsbot" / "downloads-filters.json"


def _filter(context, chat_id: int | None = None) -> dict:
    """Restore this chat's last filter selection after bot restarts."""
    data = context.chat_data
    if not data.get("dv_filter_loaded"):
        try:
            saved = json.loads(_filter_store_path().read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            saved = {}
        stored = saved.get(str(chat_id), {}) if chat_id is not None and isinstance(saved, dict) else {}
        f = _fresh_filter()
        if isinstance(stored, dict):
            for key in ("st", "src", "tag", "so"):
                if key in stored:
                    f[key] = stored[key]
            if stored.get("cats") is None and "cats" in stored:
                f["cats"] = None
            elif isinstance(stored.get("cats"), list):
                f["cats"] = [str(x) for x in stored["cats"] if isinstance(x, str)]
            if "vsrc" in stored:
                f["vsrc"] = clean_sources(stored["vsrc"])
        data["dv_f"] = f
        data["dv_filter_loaded"] = True
    f = data.get("dv_f")
    if not isinstance(f, dict):
        f = _fresh_filter()
        data["dv_f"] = f
    for key, value in DEFAULT_FILTER.items():
        f.setdefault(key, list(value) if isinstance(value, list) else value)
    return f


def view_sources(context, chat_id: int | None = None) -> list[str]:
    """This chat's 🔀 Sources choice for Running / Past (default: bot, Sonarr, Radarr)."""
    return clean_sources(_filter(context, chat_id).get("vsrc"))


def set_view_sources(context, chat_id: int, sources) -> list[str]:
    f = _filter(context, chat_id)
    f["vsrc"] = clean_sources(sources)
    _save_filter(context, chat_id)
    return f["vsrc"]


def _save_filter(context, chat_id: int) -> None:
    """Persist only the small, non-sensitive downloads filter preference."""
    path = _filter_store_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(saved, dict):
                saved = {}
        except (OSError, ValueError, TypeError):
            saved = {}
        f = context.chat_data.get("dv_f") or DEFAULT_FILTER
        saved[str(chat_id)] = {key: f.get(key) for key in ("st", "src", "cats", "tag", "so", "vsrc")}
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(saved, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except OSError as exc:
        print(f"[downloads] couldn't persist filter preference: {exc}")


async def _fetch_all() -> list[dict]:
    return await asyncio.to_thread(torrent.qbit_downloads_all)


async def show_browse(query, context, page: int = 0, note: str = "") -> None:
    import downloads_view as dv
    msg = query.message
    dv.stop_live(context, msg.chat_id)
    if not torrent.qbit_is_configured():
        await dv._edit(context.bot, msg.chat_id, msg.message_id, dv._not_configured(),
                       InlineKeyboardMarkup([_nav_row()]))
        return
    try:
        items = await _fetch_all()
    except Exception as e:
        await dv._edit(context.bot, msg.chat_id, msg.message_id, dv._error_text(e),
                       InlineKeyboardMarkup([_tabs("br"), _nav_row()]))
        return
    f = _filter(context, msg.chat_id)
    shown = apply_filter(items, f)
    context.chat_data["dv_br"] = {t["hash"][:16]: t["hash"] for t in shown}
    context.chat_data["dv_br_page"] = page
    text, chunk, page, total = render_browse(items, f, page)
    if note:
        text = (text + f"\n\n{note}")[:4090]
    await dv._edit(context.bot, msg.chat_id, msg.message_id, text,
                   browse_keyboard(f, chunk, shown, page, total))


async def show_chooser(query, context, which: str) -> None:
    import downloads_view as dv
    msg = query.message
    try:
        items = await _fetch_all()
    except Exception as e:
        await dv._edit(context.bot, msg.chat_id, msg.message_id, dv._error_text(e),
                       InlineKeyboardMarkup([_nav_row()]))
        return
    tags = tag_counts(items)
    context.chat_data["dv_tags"] = [tg for tg, _ in tags[:TAGS_MAX]]
    context.chat_data["dv_categories"] = [name for name, _ in category_options(items)]
    title, kb = chooser(which, items, _filter(context, msg.chat_id), tags)
    await dv._edit(context.bot, msg.chat_id, msg.message_id, title, kb)


async def set_filter(query, context, key: str, value: str) -> None:
    f = _filter(context, query.message.chat_id)
    if key == "rs":   # ♻️ Reset is for this view's chips; keep the Running/Past sources
        context.chat_data["dv_f"] = dict(_fresh_filter(), vsrc=clean_sources(f.get("vsrc")))
    elif key == "st" and value in dict(STATUS):
        f["st"] = value
    elif key == "src" and value in dict(SOURCES):
        f["src"] = value
    elif key == "so" and value in dict(SORTS):
        f["so"] = value
    elif key == "cat":
        if value == "all":
            f["cats"] = None
        else:
            known = context.chat_data.get("dv_categories") or []
            try:
                category = known[int(value)]
                current = f.get("cats")
                selected = list(known) if current is None else list(current)
                if category in selected:
                    selected.remove(category)
                else:
                    selected.append(category)
                f["cats"] = selected
            except (ValueError, IndexError):
                pass
    elif key == "tg":
        if value == "-":
            f["tag"] = ""
        elif value == "u":
            f["tag"] = _UNTAGGED
        else:
            known = context.chat_data.get("dv_tags") or []
            try:
                f["tag"] = known[int(value)]
            except (ValueError, IndexError):
                pass
    _save_filter(context, query.message.chat_id)
    await show_browse(query, context, 0)


async def show_seeding(query, context) -> None:
    f = _filter(context, query.message.chat_id)
    f["st"] = "seed"
    if f.get("so") == "new":
        f["so"] = "speed"
    _save_filter(context, query.message.chat_id)
    await show_browse(query, context, 0)


async def show_force(query, context) -> None:
    """⚡ shortcut from 🟢 Running: open the list on what force start helps most:
    queued (held back by qBit's queue limits), else stalled, else downloading."""
    f = _filter(context, query.message.chat_id)
    try:
        items = await _fetch_all()
    except Exception:
        items = []
    counts = status_counts(items, dict(f, tag=""))
    f["st"] = next((k for k in ("queue", "stall", "dl") if counts.get(k)), "dl")
    f["tag"] = ""
    _save_filter(context, query.message.chat_id)
    await show_browse(query, context, 0, note="⚡ Tap a # → <b>Force start</b>, or ⚡ Force all below.")


def _full_hash(context, h16: str) -> str:
    h = (context.chat_data.get("dv_br") or {}).get(h16)
    if h:
        return h
    t = (context.chat_data.get("dv_del") or {}).get(h16)
    return t["hash"] if t else ""


async def show_item(query, context, h16: str, note: str = "") -> None:
    import downloads_view as dv
    msg = query.message
    h = _full_hash(context, h16)
    try:
        found = await asyncio.to_thread(torrent.qbit_routed().info, [h]) if h else []
    except Exception as e:
        await dv._edit(context.bot, msg.chat_id, msg.message_id, dv._error_text(e),
                       InlineKeyboardMarkup([[InlineKeyboardButton("↩️ Back to list", callback_data="dv:br:0")]]))
        return
    if not found:
        await show_browse(query, context, context.chat_data.get("dv_br_page", 0),
                          note="⚠️ That torrent is gone (or the list was out of date) — refreshed.")
        return
    t = found[0]
    # So 🗑 Delete on the card reuses the normal delete confirmation.
    context.chat_data["dv_del"] = {t["hash"][:16]: t}
    context.chat_data["dv_del_page"] = 0
    text = render_item(t) + (f"\n\n{note}" if note else "")
    await dv._edit(context.bot, msg.chat_id, msg.message_id, text, item_keyboard(t))


async def do_action(query, context, h16: str, op: str) -> None:
    h = _full_hash(context, h16)
    if not h or op not in _OP_DONE:
        await show_browse(query, context, 0, note="⚠️ List was out of date — refreshed.")
        return
    try:
        await asyncio.to_thread(run_action, [h], op)
    except Exception as e:
        await show_item(query, context, h16, note=f"❌ qBittorrent: <code>{html.escape(str(e)[:150])}</code>")
        return
    print(f"[downloads] {op} {h16}")
    await asyncio.sleep(1)   # let qBit update the state before re-reading it
    await show_item(query, context, h16, note=f"{_OP_DONE[op]} ✓")


async def force_all(query, context, on: bool) -> None:
    hashes = list((context.chat_data.get("dv_br") or {}).values())
    page = context.chat_data.get("dv_br_page", 0)
    if not hashes:
        await show_browse(query, context, page, note="ℹ️ Nothing to force — the filter is empty.")
        return
    try:
        await asyncio.to_thread(run_action, hashes, "fs" if on else "nf")
    except Exception as e:
        await show_browse(query, context, page, note=f"❌ qBittorrent: <code>{html.escape(str(e)[:150])}</code>")
        return
    print(f"[downloads] force {'on' if on else 'off'} for {len(hashes)} torrent(s)")
    await asyncio.sleep(1)
    await show_browse(query, context, page,
                      note=(f"⚡ Force started {len(hashes)} torrent(s)." if on
                            else f"🚫 Stopped forcing {len(hashes)} torrent(s)."))


async def handle(query, context, parts: list[str]) -> bool:
    """Handle a dv: callback this module owns. Returns False if not ours."""
    action = parts[1] if len(parts) > 1 else ""
    if action == "br":
        try:
            page = int(parts[2]) if len(parts) > 2 else 0
        except ValueError:
            page = 0
        await show_browse(query, context, page)
    elif action == "sd":
        await show_seeding(query, context)
    elif action == "fq":
        await show_force(query, context)
    elif action == "fl" and len(parts) > 2:
        if parts[2] == "m" and len(parts) > 3:
            await show_chooser(query, context, parts[3])
        else:
            await set_filter(query, context, parts[2], parts[3] if len(parts) > 3 else "")
    elif action == "it" and len(parts) > 2:
        await show_item(query, context, parts[2])
    elif action == "ac" and len(parts) > 3:
        await do_action(query, context, parts[2], parts[3])
    elif action == "fa" and len(parts) > 2:
        await force_all(query, context, parts[2] == "1")
    else:
        return False
    return True
