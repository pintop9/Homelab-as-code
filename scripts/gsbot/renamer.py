"""
✏️ Episode naming for gsbot — proper capitalization, episode titles, season folders
=================================================================
Turns   Ted.Lasso.S01.1080p.WEB-DL/ted.lasso.s01e01.1080p.mkv
into    Ted Lasso/Season 01/Ted Lasso - S01E01 - Pilot.mkv

• Renaming is done by qBittorrent itself (torrents/renameFile), so the torrent
  keeps seeding and nothing is copied. Subtitles next to an episode are
  renamed with it (language tag kept). Samples / .nfo / images are left alone.
• Show name + episode titles come from TVmaze (correct capitalization). If
  TVmaze doesn't know the show, the name is title-cased from the file name.
• Options (/rename): auto-rename new show downloads, season folder style
  (Season 01 / Season 1 / S01 / none), episode style (S01E01 / s01e01 / 1x01),
  episode titles on/off, put files into Show/Season folders or rename in place.
• Every rename is logged so it can be undone (↩️ Undo).

Env
  RENAME_AUTO=on|off           default for the auto option (on)
  RENAME_INTERVAL=120          seconds between auto checks
  RENAME_SKIP_CATEGORIES=radarr,tv-sonarr,sonarr,lidarr,readarr,whisparr
                               qBittorrent categories auto-rename leaves alone: Sonarr
                               and Radarr import those themselves and can't find a
                               torrent whose files were moved (/rename still works)
  RENAME_SETTINGS_FILE / RENAME_LOG_FILE

Callback prefix "rn:"
  rn:open · rn:set:<key> · rn:p:<h16> · rn:alt:<h16>:<showid> · rn:go:<h16>
  rn:u:<h16> (undo) · rn:x (back)
"""

from __future__ import annotations

import asyncio
import collections
import html
import json
import os
import re
import threading
import time
import urllib.parse
import urllib.request

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, TelegramError
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes

try:
    import hermes as _hermes      # lets Hermes jump in on this module's alerts (/alerts → 🤖 Hermes …)
except Exception:  # noqa: BLE001
    _hermes = None

import torrent2 as torrent

try:
    import alert_log as _alert_log
except Exception:  # noqa: BLE001 — the history is optional, alerts are not
    _alert_log = None


BOT_DIR = os.path.dirname(os.path.abspath(__file__))


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name, default) or "").strip()


def _path(name: str, default: str) -> str:
    p = _env(name, default)
    return p if os.path.isabs(p) else os.path.join(BOT_DIR, p)


SETTINGS_FILE = _path("RENAME_SETTINGS_FILE", "rename_settings.json")
LOG_FILE = _path("RENAME_LOG_FILE", "rename_log.json")
INTERVAL = max(30, int(_env("RENAME_INTERVAL", "120") or "120"))
OWNER_ID = int(_env("TELEGRAM_ALLOWED_USER_ID", "0") or "0")
SKIP_CATEGORIES = {c.strip().casefold() for c in _env(
    "RENAME_SKIP_CATEGORIES", "radarr,tv-sonarr,sonarr,lidarr,readarr,whisparr").split(",") if c.strip()}

SEASON_STYLES = ["Season 01", "Season 1", "S01", "none"]
EP_STYLES = ["S01E01", "s01e01", "1x01"]
DEFAULTS = {
    "auto": _env("RENAME_AUTO", "on").lower() not in ("0", "off", "false", "no"),
    "season": "Season 01",
    "ep": "S01E01",
    "titles": True,
    "folders": True,
    "movies": True,   # rename finished movies to "Title (Year)/Title (Year).ext"
    "junk": True,     # don't download .txt/.nfo/.exe/ad images/samples in new torrents
    "notify": True,   # Telegram message after auto-renaming a completed download
}
VIDEO_EXT = {".mkv", ".mp4", ".avi", ".m4v", ".mov", ".wmv", ".ts", ".webm", ".mpg", ".mpeg"}
SUB_EXT = {".srt", ".ass", ".ssa", ".sub", ".idx", ".vtt", ".sup"}

_LOCK = threading.Lock()
_CHANGE = threading.Lock()      # one change of the settings at a time (load, edit, save)
_WORK = threading.Lock()        # an auto-rename and an undo never run at the same moment


# =============================================================
# storage
# =============================================================
def _load(path: str, default):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return default


def _save(path: str, data) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def load_settings() -> dict:
    with _LOCK:
        s = _load(SETTINGS_FILE, {})
    out = dict(DEFAULTS)
    out.update({k: v for k, v in s.items()})
    if out["season"] not in SEASON_STYLES:
        out["season"] = DEFAULTS["season"]
    if out["ep"] not in EP_STYLES:
        out["ep"] = DEFAULTS["ep"]
    out.setdefault("shows", {})
    out.setdefault("done", [])
    return out


def save_settings(s: dict) -> None:
    s["done"] = list(dict.fromkeys(s.get("done") or []))[-3000:]
    with _LOCK:
        _save(SETTINGS_FILE, s)


def change_settings(edit) -> dict:
    """Blocking. edit(settings) on what is saved now, then save: the auto job, the buttons and undo run
    side by side, and one saving an old copy would lose the others' changes. Returns the new settings."""
    with _CHANGE:
        s = load_settings()
        s.setdefault("retry", {})        # hash → {"n": failed tries, "at": not before}
        edit(s)
        save_settings(s)
        return s


def load_log() -> dict:
    with _LOCK:
        return _load(LOG_FILE, {})


def _save_log(log: dict) -> None:
    if len(log) > 150:
        for k in sorted(log, key=lambda k: log[k].get("ts", 0))[:-150]:
            log.pop(k, None)
    with _LOCK:
        _save(LOG_FILE, log)


# Basenames produced by manual renames / undos: gsbot2's "Ready to watch"
# alert skips these so re-organizing old shows doesn't re-announce them.
_IGNORE: dict[str, float] = {}


def _ignore(paths) -> None:
    now = time.time()
    for p in paths:
        _IGNORE[os.path.basename(p)] = now
    for k in [k for k, t in _IGNORE.items() if now - t > 86400]:
        _IGNORE.pop(k, None)


def should_announce(path: str) -> bool:
    t = _IGNORE.get(os.path.basename(path))
    return not (t and time.time() - t < 86400)


# =============================================================
# capitalization
# =============================================================
SMALL = {"a", "an", "the", "and", "but", "or", "nor", "for", "so", "yet", "at", "by", "in",
         "of", "on", "to", "up", "as", "vs", "via", "per", "from", "with", "into", "over", "off"}
UPPER = {"us", "uk", "usa", "fbi", "cia", "csi", "ncis", "svu", "nyc", "ny", "la", "tv", "bbc",
         "hbo", "dc", "ufo", "ai", "nba", "nfl", "wwe", "abc", "cbs", "nbc", "mtv", "jag", "swat", "pd"}
_ROMAN = re.compile(r"^(?:x{0,3})(?:ix|iv|v?i{0,3})$", re.I)


def _cap_part(p: str) -> str:
    if not p:
        return p
    if not (p.islower() or p.isupper()) or any(ch.isdigit() for ch in p):
        return p  # mixed case (McDonald, iCarly) or numbers (9-1-1, 24) — keep
    low = p.lower()
    if low in UPPER:
        return low.upper()
    if len(low) <= 4 and _ROMAN.match(low):
        return low.upper()
    m = re.match(r"^([od])'([a-z]{2,})$", low)
    if m:
        return f"{m.group(1).upper()}'{m.group(2).capitalize()}"
    return low[0].upper() + low[1:]


def _cap_word(w: str) -> str:
    m = re.match(r"^(\W*)(.*?)(\W*)$", w)
    pre, core, post = m.groups()
    return pre + "-".join(_cap_part(x) for x in core.split("-")) + post


def title_case(text: str) -> str:
    """'ted lasso' → 'Ted Lasso', 'the lord of the rings' → 'The Lord of the Rings',
    'law and order svu' → 'Law and Order SVU', "grey's anatomy" → "Grey's Anatomy"."""
    words = text.split()
    out = []
    for i, w in enumerate(words):
        core = re.sub(r"^\W+|\W+$", "", w).lower()
        after_break = i > 0 and re.search(r"[:\-–—]$", words[i - 1])
        if 0 < i < len(words) - 1 and core in SMALL and not after_break and (w.islower() or w.isupper()):
            out.append(w.lower())
        else:
            out.append(_cap_word(w))
    return " ".join(out)


def safe_name(text: str) -> str:
    """Make a string safe as a file/folder name on Linux, SMB and Windows."""
    text = text.replace(":", " -").replace("/", "-").replace("\\", "-")
    text = re.sub(r'[<>"|?*\x00-\x1f]', "", text)
    text = re.sub(r"\s+", " ", text).strip().rstrip(". ")
    return text


# =============================================================
# parsing file names
# =============================================================
_SXE = re.compile(r"(?i)(?<![a-z0-9])s(\d{1,2})[ ._]?e(\d{1,3})((?:-?e\d{1,3}|-\d{1,3}(?![\dp]))*)")
_NXN = re.compile(r"(?i)(?<![\d])(\d{1,2})x(\d{2,3})(?![\d])")
_SEASON = re.compile(r"(?i)(?<![a-z0-9])(?:s(\d{1,2})(?![\de])|season[ ._-]*(\d{1,2}))(?!\d)")
_EP_ONLY = re.compile(r"(?i)(?:^|[ ._-])(?:e|ep|episode)[ ._-]*(\d{1,3})(?!\d)|^(\d{1,3})(?=[ ._-])")
_YEAR = re.compile(r"(?<!\d)((?:19|20)\d{2})(?!\d)")
_JUNK_PREFIX = re.compile(r"^(?:\[[^\]]*\]\s*|www\.[^\s]+\s*-\s*|\([^)]*\)\s*)+", re.I)


# Site tags and ads that end up in release names: "www.UIndex.org    -    ", "【高清… www.X.com】",
# "[EZTVx.to]", "[TGx]", "[YTS.MX]", "(pimprg)".
# The domain part stops at the first ".tld" followed by a non-letter, so "www.UIndex.com.Dune.2021" keeps "Dune.2021".
_SITE_TAG = re.compile(r"(?i)【[^】]*】|\[[^\]]*(?:\.(?:com|org|net|to|mx|am|ag|lt|bz|gg|cc|re|io|st)|tgx|eztv|yts|rarbg)[^\]]*\]"
                       r"|\b(?:https?://)?www\.[a-z0-9-]+(?:\.[a-z0-9-]+)*?\.[a-z]{2,6}(?![a-z0-9])[\s_]*-?[\s_]*")
# UIndex tags in any form: "www.uindex.com", "UIndex.org", "[uindex]", "UIndex - ", "uindex_".
_UINDEX = re.compile(r"(?i)(?<![a-z0-9])(?:https?://)?(?:www\.)?uindex(?:\.[a-z]{2,6})?(?![a-z0-9])[\s_]*-?[\s_]*")


def strip_site_tags(text: str) -> str:
    """Remove site tags / ads ("www.UIndex.com - ", "[EZTVx.to]", 【…】) from a name; keeps everything else."""
    text = _UINDEX.sub(" ", text or "")
    text = _SITE_TAG.sub(" ", text)
    text = re.sub(r"[\[(]\s*[\])]", " ", text)          # brackets left empty
    return re.sub(r"\s+", " ", text).strip(" -._")


def shown_name(name: str) -> str:
    """A torrent or file name as the bot shows it: site tags dropped (the real name is never changed)."""
    return strip_site_tags(name) or name


def strip_foreign(text: str) -> str:
    """Remove site tags / ads and any non-Latin letters (Chinese, Arabic, …) from a name."""
    text = strip_site_tags(text)
    text = "".join(ch for ch in text if ord(ch) < 0x250 or not ch.isalpha())
    text = re.sub(r"[\[(]\s*[\])]", " ", text)          # brackets left empty
    return re.sub(r"\s+", " ", text).strip(" -._")


def _clean_hint(text: str) -> tuple[str, int | None]:
    text = strip_foreign(text)
    text = _JUNK_PREFIX.sub("", text or "")
    text = re.sub(r"[._]+", " ", text)
    text = re.sub(r"\s+-\s*$|^\s*-\s+", "", text).strip(" -")
    year = None
    m = _YEAR.search(text)
    if m and m.start() > 0:
        year = int(m.group(1))
        text = (text[:m.start()] + text[m.end():]).strip(" -()[]")
    text = re.sub(r"[\[\]()]", " ", text)
    return re.sub(r"\s+", " ", text).strip(" -"), year


def parse_episode(rel_path: str) -> dict | None:
    """{'season', 'episodes', 'hint', 'year'} for a file path inside a torrent, or None."""
    base = os.path.basename(rel_path)
    stem = os.path.splitext(base)[0]
    dirs = rel_path.split("/")[:-1]
    m = _SXE.search(stem)
    if m:
        season, first = int(m.group(1)), int(m.group(2))
        eps = [first]
        for x in re.findall(r"\d{1,3}", m.group(3) or ""):
            n = int(x)
            if first < n <= first + 10 and n not in eps:
                eps.append(n)
        if len(eps) == 2 and eps[1] > eps[0] + 1:
            eps = list(range(eps[0], eps[1] + 1))
        hint = stem[:m.start()]
    else:
        m = _NXN.search(stem)
        if m:
            season, eps, hint = int(m.group(1)), [int(m.group(2))], stem[:m.start()]
        else:
            season = None
            for d in reversed(dirs):
                sm = _SEASON.search(d)
                if sm:
                    season = int(sm.group(1) or sm.group(2))
                    break
            em = _EP_ONLY.search(stem)
            if season is None or not em:
                return None
            eps, hint = [int(em.group(1) or em.group(2))], ""
    hint, year = _clean_hint(hint)
    if not re.search(r"[a-zA-Z]", hint):
        hint = ""
    if not hint:
        for d in reversed(dirs):  # "Ted.Lasso.S01.1080p" → "Ted Lasso", "Breaking Bad" → itself
            if re.fullmatch(r"(?i)\s*(subs?|subtitles?|samples?|extras?|featurettes?|specials?)\s*", d):
                continue
            cut = _SEASON.search(d) or _SXE.search(d)
            h, y = _clean_hint(d[:cut.start()] if cut else d)
            if re.search(r"[a-zA-Z]", h):
                hint, year = h, year or y
                break
    return {"season": season, "episodes": eps, "hint": hint, "year": year}


def _sub_lang(stem: str) -> str:
    m = re.search(r"(?i)\.([a-z]{2,3}(?:[._-][a-z]{2,4})?(?:[._-](?:forced|sdh|cc|hi))?)$", stem)
    if m and not re.search(r"(?i)\d|^(?:web|dl|hd|x26|h26|aac|dts|mkv)", m.group(1)):
        return "." + m.group(1)
    m = re.search(r"(?i)\.(forced|sdh)$", stem)
    return "." + m.group(1) if m else ""


# =============================================================
# TVmaze
# =============================================================
_SHOW_CACHE: dict[str, tuple[float, dict | None, list]] = {}
_EP_CACHE: dict[int, tuple[float, dict]] = {}


def _norm(s: str) -> list[str]:
    return torrent._norm_name(s)


def lookup_show(hint: str, year: int | None = None, override: int | None = None) -> tuple[dict | None, list]:
    """Blocking. (best show or None, candidate shows) for a cleaned name hint."""
    if override:
        show = torrent._tvmaze_get(f"/shows/{int(override)}")
        return show, [show]
    key = f"{' '.join(_norm(hint))}|{year or ''}"
    hit = _SHOW_CACHE.get(key)
    if hit and time.time() - hit[0] < 6 * 3600:
        return hit[1], hit[2]
    data = torrent._tvmaze_get("/search/shows?" + urllib.parse.urlencode({"q": hint}))
    shows = [d["show"] for d in data if d.get("show")][:6]
    want = _norm(hint)
    exact = [s for s in shows if _norm(s.get("name", "")) == want]
    best = None
    pool = exact or shows
    if year:
        best = next((s for s in pool if (s.get("premiered") or "").startswith(str(year))), None)
    if best is None and exact:
        best = max(exact, key=lambda s: int(s.get("weight") or 0))
    if best is None and shows:
        a, b = set(want), set(_norm(shows[0].get("name", "")))
        if a and b and len(a & b) / max(len(a), len(b)) >= 0.5:
            best = shows[0]
    if best is not None and len(exact) > 1:
        best = dict(best, _ambiguous=True)
    _SHOW_CACHE[key] = (time.time(), best, shows)
    return best, shows


def episode_titles(show_id: int) -> dict:
    hit = _EP_CACHE.get(show_id)
    if hit and time.time() - hit[0] < 6 * 3600:
        return hit[1]
    eps = torrent._tvmaze_get(f"/shows/{int(show_id)}/episodes?specials=1")
    out = {}
    for e in eps:
        if e.get("season") is not None and e.get("number") is not None:
            out[(int(e["season"]), int(e["number"]))] = (e.get("name") or "").strip()
    _EP_CACHE[show_id] = (time.time(), out)
    return out


def show_display_name(show: dict) -> str:
    name = show.get("name") or "?"
    if show.get("_ambiguous") and (show.get("premiered") or "")[:4]:
        name += f" ({show['premiered'][:4]})"
    return name


# =============================================================
# building the plan
# =============================================================
def ep_tag(season: int, eps: list[int], style: str) -> str:
    if style == "1x01":
        return f"{season}x{eps[0]:02d}" + (f"-{eps[-1]:02d}" if len(eps) > 1 else "")
    tag = f"S{season:02d}E{eps[0]:02d}" + (f"-E{eps[-1]:02d}" if len(eps) > 1 else "")
    return tag.lower() if style == "s01e01" else tag


def season_dir(season: int, style: str) -> str:
    if style == "none":
        return ""
    if season == 0 and style != "S01":
        return "Specials"
    return {"Season 01": f"Season {season:02d}", "Season 1": f"Season {season}",
            "S01": f"S{season:02d}"}[style]


def example(s: dict) -> str:
    name = f"Ted Lasso - {ep_tag(1, [1], s['ep'])}" + (" - Pilot" if s["titles"] else "") + ".mkv"
    if not s["folders"]:
        return name
    sd = season_dir(1, s["season"])
    return "Ted Lasso/" + (sd + "/" if sd else "") + name


def _episode_title(titles: dict, season: int, eps: list[int]) -> str:
    names = [titles.get((season, e)) or "" for e in eps]
    names = [n for n in names if n]
    if not names:
        return ""
    if len(names) > 1:
        # "Part One (1)" + "Part One (2)" → "Part One (1) & Part One (2)"
        names = list(dict.fromkeys(names))
    t = " & ".join(names)
    return t[:120].rstrip()


def _target(show: str, season: int, eps: list[int], title: str, ext: str, old: str, s: dict) -> str:
    name = f"{show} - {ep_tag(season, eps, s['ep'])}" + (f" - {safe_name(title)}" if title else "")
    name = safe_name(name)[:200] + ext
    if not s["folders"]:
        d = os.path.dirname(old)
        return f"{d}/{name}" if d else name
    sd = season_dir(season, s["season"])
    return "/".join(x for x in (show, sd, name) if x)


def is_show_torrent(t: dict) -> bool:
    sp = (t.get("save_path") or "").rstrip("/")
    shows = torrent.QBIT_SHOWS_PATH.rstrip("/")
    movies = torrent.QBIT_MOVIES_PATH.rstrip("/")
    if shows and (sp == shows or sp.startswith(shows + "/")):
        return True
    if movies and (sp == movies or sp.startswith(movies + "/")):
        return False
    name = t.get("name") or ""
    return bool(_SXE.search(name) or _SEASON.search(name))


def library_folders(host_dir: str) -> list[str] | None:
    """Blocking. Names of the folders right inside host_dir on the machine with the drives (None = can't tell)."""
    import shlex
    import media_host
    rc, out = media_host.run(f"find {shlex.quote(host_dir)} -mindepth 1 -maxdepth 1 -type d -printf '%f\\n'",
                             timeout=20)
    return [ln for ln in out.splitlines() if ln and not ln.startswith(".")] if rc == 0 else None


def existing_show_folder(t: dict, show_name: str, release: str = "", folders=None) -> str:
    """The show's folder already at the top of the Shows library ("Jujutsu Kaisen (2020)", Sonarr's
    or an earlier download's), so a new season goes in with the others: Jellyfin makes one show per
    top folder. Only for a torrent saved at the top of the library; else show_name as it is."""
    import showfolders
    import library_sort
    save = library_sort._host(t.get("save_path") or "").rstrip("/")
    shows = library_sort._host(torrent.QBIT_SHOWS_PATH).rstrip("/")
    if not save or save != shows:
        return show_name
    try:
        folders = library_folders(save) if folders is None else folders
    except Exception as e:  # noqa: BLE001 — drives away: a new folder, as before
        print(f"[rename] listing {save}: {e!r}")
        folders = None
    if not folders:
        return show_name
    aliases = showfolders.load_aliases()
    hit = showfolders.find_folder(show_name, folders, aliases)
    # the show's name often has no year (a pick in /rename, TVmaze down): the release's year,
    # when it has one, must still agree, or "Ghosts.2021.S04" lands in "Ghosts (2019)"
    ry = showfolders.show_key(release)[1] if release else None
    if hit and ry and showfolders.show_key(hit)[1] not in (None, ry):
        hit = None
    hit = hit or (showfolders.find_folder(release, folders, aliases) if release else None)
    return hit or show_name


def make_plan(t: dict, s: dict, override: int | None = None, keep=()) -> dict:
    """Blocking. Work out the new name of every episode file in a torrent.
    keep: names an earlier, partly failed round gave; they stay as they are."""
    plan = {"hash": t["hash"], "name": t.get("name") or "?", "pairs": [], "skipped": [],
            "show": None, "candidates": [], "note": "", "hint": ""}
    files = torrent._get_qbit().files(t["hash"])
    names = [f.get("name") or "" for f in files]
    videos = []
    for f in files:
        rel = f.get("name") or ""
        ext = os.path.splitext(rel)[1].lower()
        if ext not in VIDEO_EXT:
            continue
        if re.search(r"(?i)(^|[ ._\-/])sample([ ._\-/]|$)", rel) and int(f.get("size") or 0) < 300 * 1024 ** 2:
            continue
        info = parse_episode(rel)
        if info is None:
            plan["skipped"].append((rel, "no season/episode number in the name"))
            continue
        videos.append((rel, ext, info))
    if not videos:
        plan["note"] = "No episode numbers (S01E01) found in the file names."
        return plan
    hints = collections.Counter(v[2]["hint"] for v in videos if v[2]["hint"])
    hint = hints.most_common(1)[0][0] if hints else _clean_hint(re.split(r"(?i)[ ._-]s\d{1,2}", plan["name"])[0])[0]
    year = next((v[2]["year"] for v in videos if v[2]["year"]), None) or _clean_hint(plan["name"])[1]
    plan["hint"] = hint
    override = override or (s.get("shows") or {}).get(" ".join(_norm(hint)))
    titles: dict = {}
    try:
        best, cands = lookup_show(hint, year, override)
        plan["candidates"] = [{"id": c["id"], "label": torrent._show_label(c)} for c in cands[:4]]
        if best:
            plan["show"] = {"id": best["id"], "label": torrent._show_label(best), "name": show_display_name(best)}
            if s["titles"]:
                titles = episode_titles(best["id"])
    except Exception as e:
        plan["note"] = f"TVmaze unavailable ({str(e)[:80]}) — names without episode titles."
    show_name = safe_name(strip_foreign(plan["show"]["name"] if plan["show"] else title_case(hint or "Unknown Show"))
                          or "Unknown Show")
    if not plan["show"] and not plan["note"]:
        plan["note"] = "TVmaze didn't recognize the show — name capitalized from the file name, no episode titles."
    if s["folders"]:
        show_name = existing_show_folder(t, show_name, plan["name"])

    taken = set(names)
    by_ep: dict[tuple, str] = {}
    for rel, ext, info in sorted(videos, key=lambda v: (v[2]["season"], v[2]["episodes"])):
        title = _episode_title(titles, info["season"], info["episodes"]) if s["titles"] else ""
        new = _target(show_name, info["season"], info["episodes"], title, ext, rel, s)
        if new == rel or rel in keep:
            by_ep[(info["season"], tuple(info["episodes"]))] = os.path.splitext(rel)[0]
            continue
        if new in taken:
            plan["skipped"].append((rel, "another file already has that name"))
            continue
        taken.add(new)
        plan["pairs"].append((rel, new))
        by_ep[(info["season"], tuple(info["episodes"]))] = os.path.splitext(new)[0]
    # subtitles follow their episode
    for rel in names:
        ext = os.path.splitext(rel)[1].lower()
        if ext not in SUB_EXT:
            continue
        info = parse_episode(rel)
        base = by_ep.get((info["season"], tuple(info["episodes"]))) if info else None
        if not base or rel.startswith(base + "."):     # no episode here, or named after it already
            continue
        new = base + _sub_lang(os.path.splitext(rel)[0]) + ext
        n = 2
        while new in taken:
            new = f"{base}{_sub_lang(os.path.splitext(rel)[0])}.{n}{ext}"
            n += 1
        if new != rel:
            taken.add(new)
            plan["pairs"].append((rel, new))
    return plan


NAME_TAKEN = "a file with that name already exists"


def apply_plan(plan: dict, *, manual: bool) -> tuple[list, list]:
    """Blocking. Rename through qBittorrent. Returns (done_pairs, errors)."""
    qb = torrent._get_qbit()
    done, errors = [], []
    for old, new in plan["pairs"]:
        try:
            qb._call("/api/v2/torrents/renameFile", {"hash": plan["hash"], "oldPath": old, "newPath": new})
            done.append((old, new))
        except Exception as e:
            msg = str(e)
            if "409" in msg:
                msg = NAME_TAKEN
            errors.append((old, msg[:120]))
    if done:
        log = load_log()
        prev = log.get(plan["hash"], {}).get("pairs") or []
        # chain with an earlier rename so Undo always returns to the original
        orig = {n: o for o, n in prev}
        merged = [(orig.get(o, o), n) for o, n in done]
        kept = [(o, n) for o, n in prev if n not in {d[0] for d in done}]
        log[plan["hash"]] = {"name": plan["name"], "pairs": kept + merged, "ts": time.time(),
                             "show": (plan.get("show") or {}).get("label") or plan.get("hint")}
        _save_log(log)
        if manual:
            _ignore(n for _, n in done)
    print(f"[rename] {plan['name'][:60]!r}: {len(done)} renamed, {len(errors)} failed")
    return done, errors


# =============================================================
# 🎬 movies: "Title (Year)/Title (Year).ext"
# =============================================================
_QUALITY_CUT = re.compile(r"(?i)[ ._(\[-](?:2160p|1080p|720p|480p|4k|uhd|hdr|bluray|blu-ray|brrip|bdrip|web-?dl|"
                          r"webrip|hdtv|dvdrip|x26[45]|h\.?26[45]|hevc|remux|repack|proper|extended|remastered)\b")
TMDB_KEY = _env("TMDB_API_KEY", "")


def parse_movie(name: str) -> tuple[str, int | None]:
    """'www.X.org - The.Big.Short.2015.1080p.BluRay' → ('The Big Short', 2015)."""
    text = strip_foreign(os.path.splitext(name)[0] if os.path.splitext(name)[1].lower() in VIDEO_EXT else name)
    text = _JUNK_PREFIX.sub("", text)
    text = re.sub(r"[._]+", " ", text)
    year = None
    for m in _YEAR.finditer(text):
        if m.start() > 0:            # "2012 (2009)" → the 2nd number is the year
            year = int(m.group(1))
            text = text[:m.start()]
            break
    m = _QUALITY_CUT.search(text)
    if m:
        text = text[:m.start()]
    text = re.sub(r"[\[\]()]", " ", text)
    text = re.sub(r"^\W+|\W+$", "", re.sub(r"\s+", " ", text))   # stray "·" / "-" left by removed tags
    return title_case(text), year


def tmdb_movie(title: str, year: int | None) -> tuple[str, int | None] | None:
    """Official English title + year from TMDB (None when unknown / no key)."""
    if not (TMDB_KEY and title):
        return None
    q = {"api_key": TMDB_KEY, "query": title, "language": "en-US"}
    if year:
        q["year"] = year
    try:
        with urllib.request.urlopen("https://api.themoviedb.org/3/search/movie?" + urllib.parse.urlencode(q),
                                    timeout=15) as r:
            res = (json.loads(r.read()).get("results") or [])
    except Exception as e:
        print(f"[rename] TMDB lookup failed: {e}")
        return None
    if not res and year:
        return tmdb_movie(title, None)
    if not res:
        return None
    best = res[0]
    y = (best.get("release_date") or "")[:4]
    return best.get("title") or title, int(y) if y.isdigit() else year


def is_movie_torrent(t: dict) -> bool:
    sp = (t.get("save_path") or "").rstrip("/")
    movies = torrent.QBIT_MOVIES_PATH.rstrip("/")
    if not movies or not (sp == movies or sp.startswith(movies + "/")):
        return False
    return "/." not in sp[len(movies):]      # .radarr: Radarr names those itself


def make_movie_plan(t: dict, keep=()) -> dict:
    """Blocking. Main video → 'Title (Year)/Title (Year).ext', subtitles follow it. keep: as in make_plan."""
    plan = {"hash": t["hash"], "name": t.get("name") or "?", "pairs": [], "skipped": [],
            "show": None, "candidates": [], "note": "", "hint": ""}
    files = torrent._get_qbit().files(t["hash"])
    vids = [f for f in files if os.path.splitext(f.get("name") or "")[1].lower() in VIDEO_EXT
            and not re.search(r"(?i)(^|[ ._\-/])(sample|trailer|featurette|extras?)([ ._\-/]|$)", f.get("name") or "")]
    if not vids:
        plan["note"] = "No movie file found."
        return plan
    vids.sort(key=lambda f: -int(f.get("size") or 0))
    if len(vids) > 1 and int(vids[1].get("size") or 0) > 0.5 * int(vids[0].get("size") or 1):
        plan["note"] = "Several full-size videos (a collection?) — left as they are."
        return plan
    main = vids[0]["name"]
    title, year = parse_movie(os.path.basename(main))
    if len(title) < 2 or not year:                       # file name too poor: use the torrent name
        title2, year2 = parse_movie(plan["name"])
        title, year = (title2 or title), (year2 or year)
    found = tmdb_movie(title, year)
    if found:
        title, year = found
        plan["show"] = {"label": f"{title} ({year})" if year else title}
    name = safe_name(strip_foreign(title)) or "Movie"
    base = f"{name} ({year})" if year else name
    new = f"{base}/{base}{os.path.splitext(main)[1].lower()}"
    if main in keep:
        new = main
    if new != main:
        plan["pairs"].append((main, new))
    stem = os.path.splitext(new)[0]
    taken = {new} | {f.get("name") or "" for f in files}
    for f in files:
        rel = f.get("name") or ""
        ext = os.path.splitext(rel)[1].lower()
        if ext in SUB_EXT and not rel.startswith(stem + "."):
            sub = f"{stem}{_sub_lang(os.path.splitext(os.path.basename(rel))[0])}{ext}"
            n = 2
            while sub in taken:
                sub = f"{stem}{_sub_lang(os.path.splitext(os.path.basename(rel))[0])}.{n}{ext}"
                n += 1
            taken.add(sub)
            plan["pairs"].append((rel, sub))
    return plan


# =============================================================
# 🧹 junk: never download it
# =============================================================
JUNK_EXT = {".txt", ".nfo", ".url", ".exe", ".lnk", ".scr", ".bat", ".cmd", ".html", ".htm", ".website",
            ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".torrent", ".sfv", ".md5"}
MEDIA_OTHER = {".mp3", ".m4a", ".m4b", ".flac", ".aac", ".ogg", ".opus", ".wav", ".epub", ".pdf", ".mobi", ".azw3"}
FAKE_EXT = {".exe", ".msi", ".scr", ".lnk", ".bat", ".cmd", ".iso", ".zip", ".zipx", ".rar", ".7z"}
_JUNK_NAME = re.compile(r"(?i)uindex|downloaded from|www\.|torrent ?galaxy|rarbg|yts|eztv|(^|[ ._\-/])sample([ ._\-/]|$)")


def is_junk(rel: str) -> bool:
    ext = os.path.splitext(rel)[1].lower()
    if ext in VIDEO_EXT or ext in SUB_EXT:
        return bool(re.search(r"(?i)(^|[ ._\-/])sample([ ._\-/]|$)", rel))
    return ext in JUNK_EXT or bool(_JUNK_NAME.search(os.path.basename(rel)))


def skip_junk(t: dict) -> tuple[int, bool]:
    """Blocking. Set junk files to 'do not download'. Returns (how many, torrent has no video at all)."""
    files = torrent._get_qbit().files(t["hash"])
    if not files:
        return 0, False                                   # metadata not there yet
    junk = [str(f.get("index", i)) for i, f in enumerate(files)
            if is_junk(f.get("name") or "") and int(f.get("priority", 1)) != 0]
    has_video = any(os.path.splitext(f.get("name") or "")[1].lower() in VIDEO_EXT
                    and not is_junk(f.get("name") or "") for f in files)
    if junk and has_video:
        torrent._get_qbit()._call("/api/v2/torrents/filePrio", {"hash": t["hash"], "id": "|".join(junk), "priority": "0"})
    # fake = no video/audio/book at all, but an installer or archive (the ".exe episode" scam)
    media = has_video or any(os.path.splitext(f.get("name") or "")[1].lower() in MEDIA_OTHER for f in files)
    fake = not media and any(os.path.splitext(f.get("name") or "")[1].lower() in FAKE_EXT for f in files)
    return (len(junk) if has_video else 0), fake


def undo(full_hash: str) -> tuple[int, list]:
    with _WORK:
        return _undo(full_hash)


def _undo(full_hash: str) -> tuple[int, list]:
    log = load_log()
    entry = log.get(full_hash)
    if not entry:
        return 0, ["nothing to undo"]
    qb = torrent._get_qbit()
    current = {f.get("name") for f in qb.files(full_hash)}
    ok, errors, left = 0, [], []
    for old, new in entry["pairs"]:
        if new not in current:
            continue
        try:
            qb._call("/api/v2/torrents/renameFile", {"hash": full_hash, "oldPath": new, "newPath": old})
            ok += 1
        except Exception as e:
            errors.append(str(e)[:120])
            left.append((old, new))
    _ignore(o for o, _ in entry["pairs"])
    if left:
        entry["pairs"] = left
    else:
        log.pop(full_hash, None)
    _save_log(log)

    def no_retry(s: dict) -> None:       # auto-rename must not do again what you undid
        if s["retry"].pop(full_hash, None):
            s["done"].append(full_hash)
    change_settings(no_retry)
    print(f"[rename] undo {entry.get('name', '?')[:60]!r}: {ok} restored, {len(errors)} failed")
    return ok, errors


def _find_hash(prefix: str) -> str | None:
    for h in load_log():
        if h.startswith(prefix):
            return h
    return None


# =============================================================
# auto-rename new show downloads
# =============================================================
def arr_owned(t: dict) -> bool:
    """Sonarr's / Radarr's grab: they import it from where qBittorrent put it."""
    return (t.get("category") or "").strip().casefold() in SKIP_CATEGORIES


def baseline(s: dict) -> None:
    """Mark everything already complete as done, so turning auto on never
    rearranges an existing library (use /rename for those)."""
    items = torrent.qbit_downloads(category="")
    s["done"] = list(s.get("done") or []) + [t["hash"] for t in items if float(t.get("progress") or 0) >= 1]
    s["baseline"] = time.time()


def _baselined(st: dict, s: dict) -> None:
    """Put what baseline(s) found into the saved settings st."""
    st["done"] = st["done"] + s["done"]
    st["baseline"] = s["baseline"]


MAX_TRIES = 5
RETRY_WAITS = (300, 900, 3600, 4 * 3600)      # after the 1st … 4th failed try


def _auto_rename(t: dict, s: dict) -> tuple[bool, list, list] | None:
    """Blocking. Rename one finished torrent: (is a movie, done pairs, errors), or None when there is
    nothing to do (Sonarr's/Radarr's, not a show or movie, already named)."""
    if arr_owned(t):
        return None
    movie = not is_show_torrent(t)
    if movie and not (s.get("movies", True) and is_movie_torrent(t)):
        return None
    # an earlier try may have renamed some files: those keep their names, also with TVmaze or TMDB down now
    keep = {new for _, new in load_log().get(t["hash"], {}).get("pairs") or []}
    kw = {"keep": keep} if keep else {}
    plan = make_movie_plan(t, **kw) if movie else make_plan(t, s, **kw)
    if not plan["pairs"]:
        return None
    return (movie, *apply_plan(plan, manual=False))


def _auto_step(t: dict) -> tuple[dict, bool, list, list, str] | None:
    """Blocking. One finished torrent of the auto job: rename it and save how it went. Returns (settings,
    is a movie, done pairs, errors, why it is given up or ""), or None when it isn't its turn."""
    h = t["hash"]
    with _WORK:
        s = load_settings()              # as it is now: you may have undone it or turned this off meanwhile
        tried = (s.get("retry") or {}).get(h) or {}
        if not s["auto"] or h in s["done"]:
            return None
        movie, ok, errs, failed = False, [], [], ""
        try:
            if (float(t.get("progress") or 0) < 1 or t.get("state") in ("moving", "checkingUP")
                    or tried.get("at", 0) > time.time()):
                return None
            res = _auto_rename(t, s)
            if res:
                movie, ok, errs = res
                failed = next((m for _, m in errs if m != NAME_TAKEN), "")   # a taken name stays taken
        except Exception as e:  # noqa: BLE001 — one bad torrent must not stop the ones after it
            failed = repr(e)
        n = tried.get("n", 0) + 1
        if failed:
            print(f"[rename] auto rename of {t.get('name')!r} failed (try {n} of {MAX_TRIES}): {failed}")

        def outcome(st: dict) -> None:
            if failed and n < MAX_TRIES:
                st["retry"][h] = {"n": n, "at": time.time() + RETRY_WAITS[n - 1]}
            else:
                st["retry"].pop(h, None)
                st["done"].append(h)
        return change_settings(outcome), movie, ok, errs, failed if n >= MAX_TRIES else ""


async def auto_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    s = await asyncio.to_thread(load_settings)
    if not s["auto"] or not torrent.qbit_is_configured() or torrent.pi_qbit_parked():
        return            # off, not set up, or the Pi's qBittorrent is off on purpose (/schedule)
    try:
        if not s.get("baseline"):
            await asyncio.to_thread(baseline, s)
            await asyncio.to_thread(change_settings, lambda st: _baselined(st, s))
            print(f"[rename] auto baseline: {len(s['done'])} existing torrent(s) left as they are")
            return
        items = await asyncio.to_thread(torrent.qbit_downloads, "")
    except Exception as e:
        print(f"[rename] auto check failed: {e}")
        return
    done = set(s["done"])
    if s.get("junk", True):
        junked = s.setdefault("junked", [])
        before = len(junked)
        for t in items:
            if t["hash"] in done or t["hash"] in junked:
                continue
            try:
                n, fake = await asyncio.to_thread(skip_junk, t)
            except Exception as e:
                print(f"[rename] junk check of {t.get('name')!r} failed: {e}")
                continue
            if n == 0 and not fake and not (t.get("total_size") or t.get("size")):
                continue                              # no file list yet (fetching metadata): try next round
            junked.append(t["hash"])
            if n:
                print(f"[rename] {t.get('name', '?')[:60]!r}: skipping {n} junk file(s)")
            if fake and OWNER_ID:
                try:
                    await context.bot.send_message(
                        OWNER_ID, f"⚠️ <b>{html.escape((t.get('name') or '?')[:80])}</b> has no video file in it "
                                  "(only things like .exe / .iso / .zip). That's usually a fake or malware: "
                                  "delete it in /downloads.", parse_mode="HTML")
                except TelegramError as e:
                    print(f"[rename] notify failed: {e}")
        if len(junked) > before:
            await asyncio.to_thread(change_settings, lambda st: st.update(junked=junked[-500:]))   # a short list
    left = set(s.get("retry") or {}) - {t.get("hash") for t in items}
    if left:                                          # deleted meanwhile
        await asyncio.to_thread(change_settings, lambda st: [st["retry"].pop(h, None) for h in left])
    for t in items:
        if not t.get("hash") or t["hash"] in done:
            continue
        try:
            res = await asyncio.to_thread(_auto_step, t)     # saved before any message, so none is sent twice
            if res:
                await _tell_renamed(context, t, *res)
        except Exception as e:  # noqa: BLE001
            print(f"[rename] {t.get('name')!r}: {e!r}")


async def _tell_renamed(context, t: dict, s: dict, movie: bool, ok: list, errs: list, gave_up: str) -> None:
    """The messages about one auto-renamed torrent. gave_up: why it is left as it is, after MAX_TRIES tries."""
    if gave_up and OWNER_ID:
        await context.bot.send_message(
            OWNER_ID, f"⚠️ Couldn't rename <b>{html.escape((t.get('name') or '?')[:70])}</b> after {MAX_TRIES} tries: "
                      f"<code>{html.escape(gave_up[:150])}</code>\nI leave it as it is. /rename lets you try again.",
            parse_mode="HTML")
    if ok and OWNER_ID and s.get("notify", True):
        first, again = ok[0][1], t["hash"] in s["retry"]
        text = (f"✏️ <b>Renamed {len(ok)} file(s)</b> of <b>{html.escape((t.get('name') or '?')[:70])}</b>\n"
                f"<code>{html.escape(first[:120])}</code>"
                + (f"\n… and {len(ok) - 1} more" if len(ok) > 1 else "")
                + (f"\n⚠️ {len(errs)} couldn't be renamed" + (" yet: I try again later" if again else "") if errs else "")
                + "\n<i>Seeding continues. Turn this off in /rename.</i>")
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("↩️ Undo", callback_data=f"rn:u:{t['hash'][:16]}"),
                                    InlineKeyboardButton("⚙️ Naming", callback_data="rn:open")]])
        if _alert_log:
            _alert_log.note('rename', text)
        try:
            await context.bot.send_message(OWNER_ID, text, parse_mode="HTML", reply_markup=kb)
        except TelegramError as e:
            print(f"[rename] notify failed: {e}")
        if _hermes and not again:         # a half-done rename isn't his to finish
            where = (t.get("save_path") or "").rstrip("/")
            facts = (f"The auto-renamer just finished {'a movie' if movie else 'a show'} download: "
                     f"{(t.get('name') or '?')[:100]}\nSaved under: {where}\nNew names (relative):\n"
                     + "\n".join(f"- {new}" for _, new in ok[:12])
                     + (f"\n... and {len(ok) - 12} more" if len(ok) > 12 else "")
                     + ("\nCould NOT rename:\n" + "\n".join(f"- {o}: {m}" for o, m in errs[:6]) if errs else ""))
            good, wrong = _hermes.naming_verdict([new for _, new in ok], movie)
            facts += (f"\nVERDICT (checked by the bot): {len(good)} video file(s) match the Plex/Jellyfin "
                      f"naming rules, {len(wrong)} don't"
                      + ("".join(f"\n  ✗ {w}" for w in wrong[:8]) if wrong else "") + ".")
            _hermes.notify_problem(context.application, "hermes_media", facts, key=f"rename:{t['hash']}")


# =============================================================
# Telegram UI
# =============================================================
def _is_owner(update: Update) -> bool:
    u = update.effective_user
    return not OWNER_ID or (u is not None and u.id == OWNER_ID)


def _onoff(v: bool) -> str:
    return "✅ On" if v else "❌ Off"


# Offsite box only: the bot renames through a qBittorrent next to the files, and the offsite box's files are
# the offsite box's own (the sync copies them as they are), so /rename has nothing to work on.
OFFSITE_ONLY_TEXT = ("✏️ <b>Episode naming</b>\n\nNot available with the offsite box: the bot doesn't rename "
                     "files there, and its copies arrive on the Pi under their own names. Sonarr and Radarr "
                     "name what they import; /clean drops site tags from the rest.")


async def render_panel(context, note: str = "") -> tuple[str, InlineKeyboardMarkup]:
    if torrent.offsite_only():
        return OFFSITE_ONLY_TEXT, InlineKeyboardMarkup([])
    s = await asyncio.to_thread(load_settings)
    log = await asyncio.to_thread(load_log)
    # The buttons below show each setting; the quote says what they do, opened only if you want it.
    lines = ["✏️ <b>Episode naming</b>",
             f"Example: <code>{html.escape(example(s))}</code>",
             f"🤖 Auto-rename new show downloads: <b>{_onoff(s['auto'])}</b>",
             "<blockquote expandable>"
             "📁 Season folder name · 🏷 episode format\n"
             "📝 Titles: episode titles from TVmaze\n"
             "🗂 Folders: move files into Show/Season folders"
             + ("" if s['folders'] else " (off: renamed in place)") + "\n"
             "🎬 Movies: Title (Year), English title from TMDB\n"
             "🧹 Skip junk: .txt/.nfo/.exe, ads, samples\n"
             "🔔 Rename alerts: a message after each auto-rename\n"
             "Site tags and non-English text are left out of names. qBittorrent renames the files, "
             "so seeding keeps working. Auto-rename leaves Sonarr/Radarr downloads alone: they name their own."
             "</blockquote>"]
    rows = [
        [InlineKeyboardButton(f"🤖 Auto: {'On' if s['auto'] else 'Off'}", callback_data="rn:set:auto"),
         InlineKeyboardButton(f"📁 {s['season']}", callback_data="rn:set:season")],
        [InlineKeyboardButton(f"🏷 {s['ep']}", callback_data="rn:set:ep"),
         InlineKeyboardButton(f"📝 Titles: {'On' if s['titles'] else 'Off'}", callback_data="rn:set:titles"),
         InlineKeyboardButton(f"🗂 Folders: {'On' if s['folders'] else 'Off'}", callback_data="rn:set:folders")],
        [InlineKeyboardButton(f"🎬 Movies: {'On' if s.get('movies', True) else 'Off'}", callback_data="rn:set:movies"),
         InlineKeyboardButton(f"🧹 Skip junk: {'On' if s.get('junk', True) else 'Off'}", callback_data="rn:set:junk")],
        [InlineKeyboardButton(f"🔔 Rename alerts: {'On' if s.get('notify', True) else 'Off'}", callback_data="rn:set:notify")],
    ]
    try:
        items = await asyncio.to_thread(torrent.qbit_downloads, "")
        shows = [t for t in items if float(t.get("progress") or 0) >= 1 and is_show_torrent(t)]
        shows.sort(key=lambda t: -int(t.get("completion_on") or 0))
        shows = shows[:12]
    except Exception as e:
        shows = []
        lines += ["", f"⚠️ qBittorrent: {html.escape(str(e)[:120])}"]
    context.chat_data["rn_items"] = {t["hash"][:16]: t for t in shows}
    if shows:
        lines += ["", "<b>Rename a finished show</b> (tap its number):"]
        btns = []
        for i, t in enumerate(shows, 1):
            mark = " ✅ renamed" if t["hash"] in log else ""
            lines.append(f"<b>{i}.</b> {html.escape((t.get('name') or '?')[:60])}{mark}")
            btns.append(InlineKeyboardButton(f"✏️ #{i}", callback_data=f"rn:p:{t['hash'][:16]}"))
        rows += [btns[i:i + 4] for i in range(0, len(btns), 4)]
    elif not any("qBittorrent" in l for l in lines):
        lines += ["", "<i>No finished show downloads yet.</i>"]
    if note:
        lines += ["", note]
    rows.append([InlineKeyboardButton("🔄 Refresh", callback_data="rn:open")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def render_plan(plan: dict) -> tuple[str, InlineKeyboardMarkup]:
    h16 = plan["hash"][:16]
    lines = [f"✏️ <b>Rename preview</b> — {html.escape(plan['name'][:70])}"]
    if plan["show"]:
        lines.append(f"📺 Matched: <b>{html.escape(plan['show']['label'])}</b>")
    if plan["note"]:
        lines.append(f"<i>ℹ️ {html.escape(plan['note'])}</i>")
    lines.append("")
    if plan["pairs"]:
        lines.append(f"<b>{len(plan['pairs'])} file(s)</b> will be renamed:")
        for old, new in plan["pairs"][:8]:
            lines.append(f"<code>{html.escape(os.path.basename(old)[:70])}</code>\n → <code>{html.escape(new[:110])}</code>")
        if len(plan["pairs"]) > 8:
            lines.append(f"<i>… and {len(plan['pairs']) - 8} more</i>")
    else:
        lines.append("✅ <b>Nothing to rename</b> — already named this way." if not plan["note"].startswith("No episode")
                     else "🤷 Nothing to rename.")
    if plan["skipped"]:
        lines.append(f"<i>⏭ {len(plan['skipped'])} file(s) left as they are "
                     f"({html.escape(plan['skipped'][0][1])})</i>")
    rows = []
    if plan["pairs"]:
        rows.append([InlineKeyboardButton(f"✅ Rename {len(plan['pairs'])} file(s)", callback_data=f"rn:go:{h16}")])
    alts = [c for c in plan["candidates"] if not plan["show"] or c["id"] != plan["show"]["id"]][:3]
    for c in alts:
        rows.append([InlineKeyboardButton(f"📺 Not it? → {c['label']}"[:60], callback_data=f"rn:alt:{h16}:{c['id']}")])
    if plan["hash"] in load_log():
        rows.append([InlineKeyboardButton("↩️ Undo earlier rename", callback_data=f"rn:u:{h16}")])
    rows.append([InlineKeyboardButton("⬅️ Back", callback_data="rn:open")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def _edit(query, text: str, kb) -> None:
    try:
        await query.edit_message_text(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            await query.message.reply_text(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
    except TelegramError as e:
        print(f"[rename] edit failed: {e}")


async def rename_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_owner(update):
        return
    text, kb = await render_panel(context)
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    try:
        await query.answer()
    except TelegramError:
        pass
    if not _is_owner(update):
        return
    parts = (query.data or "").split(":")
    action = parts[1] if len(parts) > 1 else "open"
    arg = parts[2] if len(parts) > 2 else ""
    note = ""
    if torrent.offsite_only():      # a button on an older message: only the panel's note is left
        action = "open"
    if action == "set" and arg:
        s = await asyncio.to_thread(load_settings)
        was = {k: v for k, v in s.items() if k not in ("done", "retry", "junked")}
        if arg == "auto":
            s["auto"] = not s["auto"]
            if s["auto"]:
                try:
                    await asyncio.to_thread(baseline, s)
                except Exception as e:
                    print(f"[rename] baseline failed: {e}")
            note = ("🤖 Auto-rename is <b>on</b> — shows that finish from now on get renamed. "
                    "Use ✏️ below for ones you already have." if s["auto"] else "🤖 Auto-rename is <b>off</b>.")
        elif arg == "season":
            s["season"] = SEASON_STYLES[(SEASON_STYLES.index(s["season"]) + 1) % len(SEASON_STYLES)]
        elif arg == "ep":
            s["ep"] = EP_STYLES[(EP_STYLES.index(s["ep"]) + 1) % len(EP_STYLES)]
        elif arg in ("titles", "folders", "movies", "junk", "notify"):
            s[arg] = not s.get(arg, True)

        def pressed(st: dict) -> None:       # only what this button changed
            if arg == "auto" and s["auto"] and s.get("baseline") != was.get("baseline"):
                _baselined(st, s)
            st.update({k: s[k] for k in ("auto", "season", "ep", "titles", "folders", "movies", "junk", "notify")
                       if k in s and s[k] != was.get(k)})
        await asyncio.to_thread(change_settings, pressed)
    elif action in ("p", "alt") and arg:
        t = (context.chat_data.get("rn_items") or {}).get(arg)
        if not t:
            note = "⚠️ That list was out of date — refreshed."
        else:
            await _edit(query, f"⏳ Looking up <b>{html.escape((t.get('name') or '?')[:60])}</b>…", None)
            s = await asyncio.to_thread(load_settings)
            override = None
            if action == "alt" and len(parts) > 3:
                override = int(parts[3])
            try:
                plan = await asyncio.to_thread(make_plan, t, s, override)
            except Exception as e:
                note = f"❌ Couldn't read the torrent: <code>{html.escape(str(e)[:150])}</code>"
            else:
                if override and plan["hint"]:
                    key = " ".join(_norm(plan["hint"]))              # remember the user's pick
                    await asyncio.to_thread(change_settings, lambda st: st["shows"].__setitem__(key, override))
                context.chat_data.setdefault("rn_plans", {})[arg] = plan
                await _edit(query, *render_plan(plan))
                return
    elif action == "go" and arg:
        plan = (context.chat_data.get("rn_plans") or {}).get(arg)
        if not plan:
            note = "⚠️ That preview expired — open it again."
        else:
            await _edit(query, f"⏳ Renaming {len(plan['pairs'])} file(s)…", None)
            ok, errs = await asyncio.to_thread(apply_plan, plan, manual=True)
            text = (f"✅ <b>Renamed {len(ok)} file(s)</b> — {html.escape(plan['name'][:60])}\n"
                    + (f"<code>{html.escape(ok[0][1][:120])}</code>\n" if ok else "")
                    + "".join(f"\n⚠️ {html.escape(os.path.basename(o)[:50])}: {html.escape(m)}" for o, m in errs[:5])
                    + "\n\n<i>Seeding continues. ↩️ Undo puts the old names back.</i>")
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("↩️ Undo", callback_data=f"rn:u:{arg}"),
                                        InlineKeyboardButton("⬅️ Back", callback_data="rn:open")]])
            await _edit(query, text, kb)
            return
    elif action == "u" and arg:
        full = _find_hash(arg)
        if not full:
            note = "ℹ️ Nothing to undo for that one."
        else:
            ok, errs = await asyncio.to_thread(undo, full)
            note = (f"↩️ Restored the original names of {ok} file(s)."
                    + (f"\n⚠️ {len(errs)} couldn't be restored: {html.escape(errs[0])}" if errs else ""))
    text, kb = await render_panel(context, note)
    await _edit(query, text, kb)


def register(app) -> None:
    app.add_handler(CallbackQueryHandler(on_callback, pattern=r"^rn:"))
    app.add_handler(CommandHandler(["rename", "naming"], rename_cmd))
    if app.job_queue:
        app.job_queue.run_repeating(auto_job, interval=INTERVAL, first=45, name="rename_auto")
    s = load_settings()
    print(f"✅ Episode naming registered  (/rename · auto={'on' if s['auto'] else 'off'} · {example(s)})")
