"""
📂 Show folders: one folder per show, so Jellyfin shows one box per show
=================================================================
Jellyfin makes one show for each folder at the top of the Shows library. A season pack saved
there as its own folder ("Lioness.S02.1080p.WEB-DL") becomes a second "Lioness" next to the
show's real folder ("Lioness (2023)"); Plex joins them by its own match, Jellyfin doesn't.

This module (standard library only, also loaded by scripts/offsite/offsite_sync.py) says which
show a folder or torrent name is about and which existing top folder already holds that show:

  show_key("Jujutsu.Kaisen.S02.1080p.NF.WEB-DL")  → ("jujutsu kaisen", None)
  show_key("Jujutsu Kaisen (2020)")               → ("jujutsu kaisen", "2020")
  find_folder("Fauda.S05.1080p", ["Fauda (2015)", "Shtisel"]) → "Fauda (2015)"

Two names are the same show when their titles match (case, dots, "The", "&" ignored) and their
years don't disagree. Names that don't match by title (TVDB's "Special Ops - Lioness" vs a
release's "Lioness") can be joined once in /clean; the join is remembered here (aliases), so the
next season goes to the same folder.

Aliases file: show_folders_state.json next to this file (git-ignored, like the bot's other state).
"""

from __future__ import annotations

import json
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))
# fixed, so the offsite box sync (another process, its own env) reads the same file
ALIASES_FILE = os.path.join(HERE, "show_folders_state.json")

# where a show's title ends in a release or folder name: a season / episode marker, or the first
# quality or source tag
_CUT = re.compile(
    r"(?i)(?:^|[ ._\-\[(])(?:"
    r"s\d{1,4}(?:[ ._-]?e\d{1,4})?(?:-s?\d{1,4})?"          # S02, S02E05, S01-S03
    r"|season[ ._-]?\d{1,4}|seasons?[ ._-]?\d{1,4}[ ._-]?(?:-|to)[ ._-]?\d{1,4}"
    r"|\d{1,2}x\d{2,3}"                                      # 2x05
    r"|complete|integrale|mini[ ._-]?series"
    r"|2160p|1080p|720p|576p|480p|4k|uhd|web[ ._-]?dl|webrip|web|hdtv|bluray|blu[ ._-]?ray|bdrip|brrip"
    r"|dvdrip|x26[45]|h[ ._]?26[45]|hevc|remux|proper|repack|multi|dual[ ._-]?audio"
    r")(?=$|[ ._\-\])\[(])")
_SITE = re.compile(r"(?i)(?:\[[^\]]*\]|【[^】]*】|\bwww\.[^\s]+?\.(?:com|org|net|to|mx|am|ag|lt|bz|gg|cc|re|io|st)\b"
                   r"|https?://\S+)")
_YEAR_END = re.compile(r"(?:^|[ ._(\-])\(?((?:19|20)\d{2})\)?$")
_COUNTRY_END = re.compile(r"(?i)[ ._(]\(?(us|uk|au|nz|ca)\)?$")


def _words(text: str) -> str:
    t = text.lower().replace("&", " and ").replace("'", "").replace("’", "")
    t = re.sub(r"[^0-9a-z\u00c0-\uffff]+", " ", t).strip()
    t = re.sub(r"^the ", "", t)
    return re.sub(r"\s+", " ", t)


def show_key(name: str) -> tuple[str, str | None]:
    """(title key, year or None) of a show folder, release or file name. ("", None) when no title is left."""
    n = os.path.basename((name or "").rstrip("/"))
    n = _SITE.sub(" ", n)
    n = re.sub(r"^[\s._\-:]+", "", n)
    m = _CUT.search(n)
    if m and m.start() == 0:
        return "", None                    # "Season 2", "S01": no show title in it
    if m:
        n = n[:m.start()]
    n = n.strip(" ._-([")
    year = None
    y = _YEAR_END.search(n)
    if y and y.start() > 0 and n[:y.start()].strip(" ._-("):
        year, n = y.group(1), n[:y.start()]
    n = n.strip(" ._-([")
    c = _COUNTRY_END.search(n)
    country = ""
    if c and c.start() > 0:
        country, n = c.group(1).lower(), n[:c.start()]
    key = _words(n)
    if country:
        key += f" {country}"
    return key, year


def same_show(a: str, b: str) -> bool:
    ka, ya = show_key(a)
    kb, yb = show_key(b)
    return bool(ka) and ka == kb and (not ya or not yb or ya == yb)


def has_season_marker(name: str) -> bool:
    """True for a season pack or episode name ("Lioness.S02.1080p", "Show Season 2"): a folder that
    goes INSIDE a show folder, not a show folder itself."""
    return bool(re.search(r"(?i)(?:^|[ ._\-\[(])(?:s\d{1,4}(?:[ ._-]?e\d{1,4})?|season[ ._-]?\d{1,4}|\d{1,2}x\d{2,3})"
                          r"(?=$|[ ._\-\])\[(])", os.path.basename(name or "")))


def load_aliases(path: str | None = None) -> dict[str, str]:
    """{title key: show folder name} remembered from joins in /clean."""
    try:
        with open(path or ALIASES_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
        return {str(k): str(v) for k, v in (data.get("aliases") or {}).items() if k and v}
    except (OSError, ValueError, AttributeError):
        return {}


def save_aliases(new: dict[str, str], path: str | None = None) -> None:
    path = path or ALIASES_FILE
    data = {"aliases": load_aliases(path)}
    data["aliases"].update({k: v for k, v in new.items() if k and v})
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1, ensure_ascii=False)
    os.replace(tmp, path)


def find_folder(name: str, folders, aliases: dict[str, str] | None = None) -> str | None:
    """The existing top folder (one of `folders`, names only) that holds the show `name` is about,
    or None. A folder that is itself a season pack is never picked as the show's folder; when two
    real show folders match, the one with a year (Sonarr's "Show (2020)") wins, then the shorter."""
    key, year = show_key(name)
    if not key:
        return None
    folders = [f for f in folders if f and not f.startswith(".")]
    alias = (aliases or {}).get(key)
    # a join remembers the title only: "Ghosts" joined into "Ghosts (2019)" must not take in
    # "Ghosts.2021.S04", another show with the same title
    if alias and alias in folders and (not year or show_key(alias)[1] in (None, year)):
        return alias
    hits = []
    for f in folders:
        if has_season_marker(f):
            continue
        k, y = show_key(f)
        if k == key and (not year or not y or y == year):
            hits.append(f)
    if not hits:
        return None
    return sorted(hits, key=lambda f: (show_key(f)[1] is None, len(f), f))[0]


_SEASON = re.compile(r"(?i)(?:^|[ ._\-\[(])(?:s|season[ ._-]?)(\d{1,2})(?=$|[ ._\-\])\[(])")
_NOT_ONE_SEASON = re.compile(
    r"(?i)(?:^|[ ._\-\[(])(?:s\d{1,4}[ ._-]?e\d{1,4}"                      # S02E05: one episode
    r"|\d{1,2}x\d{2,3}"                                                   # 2x05
    r"|s\d{1,2}[ ._-]?(?:-|to)[ ._-]?s?\d{1,2}"                           # S01-S03, S01-03
    r"|seasons?[ ._-]?\d{1,2}[ ._-]?(?:-|to|&|and)[ ._-]?\d{1,2}"         # Seasons 1-3, Season 1 & 2
    r"|complete[ ._-]series|all[ ._-]seasons)(?=$|[ ._\-\])\[(])")


def season_number(name: str) -> int | None:
    """The season a release holds when it is exactly one whole season: "Lioness.2023.S03.2160p" → 3,
    "Jujutsu Kaisen - Season 01 [2020-2021] COMPLETE" → 1. None for one episode (S02E05), several
    seasons (S01-S03, "Seasons 1-3", two different numbers) or no season in the name."""
    n = os.path.basename((name or "").rstrip("/"))
    if _NOT_ONE_SEASON.search(n):
        return None
    seasons = {int(x) for x in _SEASON.findall(n)}
    return seasons.pop() if len(seasons) == 1 else None


def season_dir(existing, number: int) -> str | None:
    """The folder among `existing` that already is this season ("Season 2", "Season 02", "season.2")."""
    for d in existing:
        m = re.fullmatch(r"(?i)season[ ._-]?0*(\d{1,2})", d.strip())
        if m and int(m.group(1)) == number:
            return d
    return None


def new_folder_name(name: str) -> str:
    """A show folder name for a release with no folder yet: "Jujutsu.Kaisen.S02.1080p" → "Jujutsu Kaisen"
    (its year in brackets when the release names one). "" when no title is left."""
    n = os.path.basename((name or "").rstrip("/"))
    n = _SITE.sub(" ", n)
    n = re.sub(r"^[\s._\-:]+", "", n)
    m = _CUT.search(n)
    if m and m.start() == 0:
        return ""
    if m:
        n = n[:m.start()]
    n = re.sub(r"[._]+", " ", n).strip(" -([")
    year = ""
    y = _YEAR_END.search(n)
    if y and y.start() > 0 and n[:y.start()].strip(" -("):
        year, n = y.group(1), n[:y.start()].strip(" -(")
    n = re.sub(r"\s+", " ", n).strip()
    n = re.sub(r'[\\/:*?"<>|]', "", n)
    if not n or n.startswith("."):
        return ""
    if n == n.lower() or n == n.upper():
        n = " ".join(w[:1].upper() + w[1:].lower() if w.isalpha() else w for w in n.split(" "))
    return f"{n} ({year})" if year else n


def folder_for(name: str, folders, aliases: dict[str, str] | None = None) -> str:
    """Where a new show download goes: the show's existing top folder, else a new clean one;
    "" when the name has no show title (leave it where it was going)."""
    if not show_key(name)[0]:
        return ""
    return find_folder(name, folders, aliases) or new_folder_name(name)


def groups(items: list[tuple[str, str]]) -> list[list[str]]:
    """Folders that are the same show. items: (folder, id) pairs; one folder may come with several ids
    (Jellyfin's TVDB / TMDB ids, a title key). Folders sharing any id are one group; only groups of
    two or more folders are returned, each sorted."""
    parent: dict[str, str] = {}

    def find(x: str) -> str:
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    owner: dict[str, str] = {}
    for folder, ident in items:
        find(folder)
        if not ident:
            continue
        if ident in owner:
            parent[find(folder)] = find(owner[ident])
        else:
            owner[ident] = folder
    out: dict[str, list[str]] = {}
    for f in parent:
        out.setdefault(find(f), []).append(f)
    return sorted(sorted(g) for g in out.values() if len(g) > 1)


def name_ids(folders) -> list[tuple[str, str]]:
    """(folder, "name:<key>") for each folder, years kept apart, so name matches feed groups()."""
    out = []
    for f in folders:
        k, y = show_key(f)
        if k:
            out.append((f, f"name:{k}"))
    # two different years under one title are two shows: keep only titles whose years agree
    years: dict[str, set] = {}
    for f in folders:
        k, y = show_key(f)
        if k and y:
            years.setdefault(k, set()).add(y)
    return [(f, i) for f, i in out if len(years.get(i[5:], set())) <= 1]
