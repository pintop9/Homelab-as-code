"""
📌 arr_watchlist.py — your Plex watchlist downloads itself, via Radarr + Sonarr  (/plexwl)
=================================================================
Radarr (movies) and Sonarr (shows) have a built-in "Plex Watchlist" import list
(works with a free Plex account, no Plex Pass). They add what you watchlist,
search Jackett, pick a release by their quality profile, send it to qBittorrent,
import it into /storage, and skip anything they already have. Items stay on
your watchlist. This module only wires that up and makes it fast:

  1. Setup (on start, adds only what's missing, never changes what you set):
     in each app a root folder (/movies, /shows), qBittorrent as download client,
     your Jackett indexers, and the Plex Watchlist list (PLEX_TOKEN).
  2. Every ARR_WATCHLIST_MINUTES it asks both apps to sync the list now
     (on their own they only check every 6 hours).
  3. When a title arrives from the watchlist you get a Telegram message.

/plexwl shows the state, with 🔄 Sync now and 🛠 Run setup again.

Public trackers first (ARR_PREFER_PUBLIC, default sonarr,radarr): in the listed apps, every Jackett
indexer gets a priority: public ones ARR_PUBLIC_PRIORITY (10), private ones such as PrivTracker
ARR_PRIVATE_PRIORITY (40). Lower wins, so between releases Sonarr rates the same (quality, custom
format score) Sonarr or Radarr takes the public one, and PrivTracker only when no public release is that good.
Checked on start and every 6 hours; only the priority changes, and only where it differs. Set
ARR_PREFER_PUBLIC=sonarr for Sonarr only, or off to leave priorities alone. This runs without
PLEX_TOKEN too.

Freeleech first (ARR_PREFER_FREELEECH, default on): in the same apps a custom format "Freeleech"
(indexer flag Freeleech, which Sonarr and Radarr read from Jackett's downloadvolumefactor 0) gets
ARR_FREELEECH_SCORE (10) in every quality profile. The apps compare quality first, then custom
format score, then indexer priority, so a freeleech PrivTracker release beats a normal one of the
same quality and never a better quality. Most public trackers carry factor 0 in Jackett too, so
they tie with freeleech and still win on priority. A profile that upgrades by custom format score
(cutoff format score above 0) is left alone, so this never starts re-downloads. A score you set
yourself (not 0) is kept.

Env
  PLEX_TOKEN                the same token /mediacheck uses (its account's watchlist is read)
  RADARR_URL / SONARR_URL   default http://127.0.0.1:7878 / :8989
  RADARR_API_KEY / SONARR_API_KEY   default: read from ARR_APPDATA/<app>/config/config.xml
  ARR_APPDATA               default /mnt/HDD/appdata
  ARR_WATCHLIST_MINUTES     default 15 (0 = no fast sync; the apps still check every 6 h). Each sync
                            reads both full libraries, so a short interval keeps Sonarr/Radarr busy;
                            /plexwl 🔄 Sync now is there when you want a title at once.
  ARR_QBIT_HOST             qBittorrent as Radarr/Sonarr reach it (default gluetun:8080)
  ARR_JACKETT_URL           Jackett as Radarr/Sonarr reach it (default http://gluetun:9117)
  ARR_QUALITY_PROFILE       profile name for new titles (default: one with "1080", else the first)

Callback prefix "aw:"
"""
from __future__ import annotations

import asyncio
import html
import json
import os
import re
import time
import urllib.error
import urllib.request

import freezeguard
import statefile
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name, default) or "").strip()


BOT_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(BOT_DIR, "arr_watchlist_state.json")
OWNER_ID = int(_env("TELEGRAM_ALLOWED_USER_ID", "0") or "0")
PLEX_TOKEN = _env("PLEX_TOKEN", "")
APPDATA = _env("ARR_APPDATA", "/mnt/HDD/appdata")
MINUTES = int(_env("ARR_WATCHLIST_MINUTES", "15") or "0")
QBIT_HOST = _env("ARR_QBIT_HOST", "gluetun:8080")
JACKETT_URL = _env("ARR_JACKETT_URL", "http://gluetun:9117").rstrip("/")
QUALITY_PROFILE = _env("ARR_QUALITY_PROFILE", "")
PREFER_PUBLIC_RAW = _env("ARR_PREFER_PUBLIC", "sonarr,radarr").lower()
PUBLIC_PRIORITY = int(_env("ARR_PUBLIC_PRIORITY", "10") or "10")
PRIVATE_PRIORITY = int(_env("ARR_PRIVATE_PRIORITY", "40") or "40")
PRIORITY_HOURS = 6
PREFER_FREELEECH = _env("ARR_PREFER_FREELEECH", "on").lower() not in ("0", "off", "false", "no", "none")
FREELEECH_SCORE = int(_env("ARR_FREELEECH_SCORE", "10") or "10")
FREELEECH_NAME = "Freeleech"
KNOWN_PRIVATE = {"privtracker", "booktracker"}
_JACKETT_ID_RE = re.compile(r"/api/v2\.0/indexers/([^/?#]+)/results/torznab", re.I)

# Per app: where it is, what it manages, and the field names that differ.
APPS = {
    "radarr": {"label": "🎬 Radarr", "url": _env("RADARR_URL", "http://127.0.0.1:7878"),
               "root": "/movies", "category": "radarr", "cat_field": "movieCategory", "torznab": 2000,
               "items": "/api/v3/movie",
               "list": {"enabled": True, "enableAuto": True, "searchOnAdd": True,
                        "monitor": "movieOnly", "minimumAvailability": "released"}},
    "sonarr": {"label": "📺 Sonarr", "url": _env("SONARR_URL", "http://127.0.0.1:8989"),
               "root": "/shows", "category": "tv-sonarr", "cat_field": "tvCategory", "torznab": 5000,
               "items": "/api/v3/series",
               "list": {"enableAutomaticAdd": True, "searchForMissingEpisodes": True,
                        "shouldMonitor": "all", "monitorNewItems": "all",
                        "seriesType": "standard", "seasonFolder": True}},
}


class ArrError(Exception):
    pass


# =============================================================
# 💾 state
# =============================================================
def load_state() -> dict:
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(st: dict) -> None:
    statefile.write_json(STATE_FILE, st)   # only when it changed


# =============================================================
# 🌐 Radarr / Sonarr API
# =============================================================
def api_key(app: str) -> str:
    key = _env(f"{app.upper()}_API_KEY")
    if key:
        return key
    try:
        with open(os.path.join(APPDATA, app, "config", "config.xml"), encoding="utf-8") as f:
            m = re.search(r"<ApiKey>([^<]+)</ApiKey>", f.read())
        return m.group(1).strip() if m else ""
    except OSError:
        return ""


def call(app: str, path: str, method: str = "GET", body=None, timeout: int = 30):
    key = api_key(app)
    if not key:
        raise ArrError(f"no API key (set {app.upper()}_API_KEY)")
    req = urllib.request.Request(
        APPS[app]["url"].rstrip("/") + path, method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={"X-Api-Key": key, "Content-Type": "application/json", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")[:300]
        raise ArrError(f"HTTP {e.code} on {path}: {detail}") from e
    except (urllib.error.URLError, OSError) as e:
        raise ArrError(f"can't reach {APPS[app]['url']}: {e}") from e
    return json.loads(raw) if raw.strip() else None


def set_fields(obj: dict, values: dict) -> dict:
    """Fill a provider schema's `fields` list by name (only names that exist)."""
    for f in obj.get("fields") or []:
        if f.get("name") in values:
            f["value"] = values[f["name"]]
    return obj


def pick_schema(schemas: list[dict], implementation: str) -> dict:
    for s in schemas or []:
        if s.get("implementation") == implementation:
            return s
    raise ArrError(f"{implementation} isn't offered by this version")


def pick_profile(profiles: list[dict], wanted: str = "") -> dict:
    if not profiles:
        raise ArrError("no quality profiles")
    if wanted:
        for p in profiles:
            if p.get("name", "").lower() == wanted.lower():
                return p
    for p in profiles:
        if "1080" in p.get("name", ""):
            return p
    return profiles[0]


def plex_list(app: str) -> dict | None:
    for lst in call(app, "/api/v3/importlist") or []:
        if lst.get("implementation") == "PlexImport":
            return lst
    return None


# =============================================================
# 🛠 setup: add only what's missing
# =============================================================
def client_problem(clients: list[dict], tags=lambda: []) -> str:
    """Why Radarr/Sonarr can't send a torrent anywhere, or ''.

    They only use a TAGGED download client for titles carrying that same tag; untagged
    titles need an untagged client. With every enabled torrent client tagged, a grab
    fails with "No download client was found without tags or a matching movie tag".
    Reported, not changed: the tags are your setting. `tags` is called (one more
    API request) only when the tag names are needed."""
    torrent = [c for c in clients or [] if c.get("protocol") == "torrent"]
    if not torrent:
        return ""                                   # setup adds qBittorrent
    on = [c for c in torrent if c.get("enable")]
    if not on:
        names = ", ".join(c.get("name", "?") for c in torrent)
        return (f"❌ the torrent download client is turned off ({names}): nothing can download. "
                "Fix: Settings → Download Clients → open it → tick Enable → Save")
    if all(c.get("tags") for c in on):
        try:
            label = {t.get("id"): t.get("label", "?") for t in tags() or []}
        except ArrError:
            label = {}                              # tag ids alone still say it
        names = "; ".join(f"{c.get('name', '?')} (tag: {', '.join(str(label.get(t, t)) for t in c['tags'])})"
                          for c in on)
        return (f"❌ every torrent download client has a tag ({names}), so titles without that tag "
                "can't be sent to it. Fix: Settings → Download Clients → open it → clear Tags → Save")
    return ""


def _qbit_categories(app_cfgs: list[dict]) -> str:
    """qBittorrent categories for Radarr/Sonarr under /downloads, the path the
    two apps and qBittorrent all see the same way. Best-effort."""
    try:
        import torrent2
        if torrent2.seedbox_only():     # no qBittorrent on the Pi to add categories to
            return ""
        qb = torrent2._get_qbit()
        qb._ensure_login()
        st, body = qb._call("/api/v2/torrents/categories")
        have = json.loads(body or b"{}") if 200 <= st < 300 else {}
        made = []
        for cfg in app_cfgs:
            if cfg["category"] not in have:
                qb._call("/api/v2/torrents/createCategory",
                         {"category": cfg["category"], "savePath": f"/downloads/{cfg['category']}"})
                made.append(cfg["category"])
        return f"qBittorrent categories added: {', '.join(made)}" if made else ""
    except Exception as e:  # noqa: BLE001 — the apps create the category themselves too
        return f"⚠️ couldn't check qBittorrent categories: {e}"


def _jackett_indexers() -> tuple[dict[str, str], str]:
    try:
        import torrent2
        ids, titles, err = torrent2.fetch_configured_indexers()
        if ids is None:
            return {}, err
        return {i: titles.get(i, i) for i in sorted(ids)}, ""
    except Exception as e:  # noqa: BLE001
        return {}, str(e)


def _jackett_top_categories() -> dict[str, set[int]]:
    """{indexer id: top Torznab categories it carries} (2000 = movies, 5000 = TV).
    Empty on any error, and then nothing is filtered out."""
    try:
        import torrent2
        status, _, body = torrent2._http_request(
            torrent2._torznab_url("all", t="indexers", configured="true"), timeout=15)
        if status == 0 or status >= 400:
            return {}
        out = {}
        for m in re.finditer(r'<indexer\s+id="([^"]+)"[^>]*>(.*?)</indexer>', body.decode("utf-8", "replace"), re.S):
            out[m.group(1)] = {int(c) // 1000 * 1000 for c in re.findall(r'<category\s+id="(\d+)"', m.group(2))}
        return out
    except Exception as e:  # noqa: BLE001 — filtering is a nicety; never block setup
        print(f"[arrwl] couldn't read Jackett categories: {e}")
        return {}


def setup_app(app: str, indexers: dict[str, str]) -> list[str]:
    """Returns human lines of what was added (or why not)."""
    cfg, out = APPS[app], []
    if not PLEX_TOKEN:
        raise ArrError("PLEX_TOKEN is empty")
    # root folder
    roots = call(app, "/api/v3/rootfolder") or []
    root = next((r["path"] for r in roots if r.get("path", "").rstrip("/") == cfg["root"]), None)
    root = root or (roots[0]["path"] if roots else None)
    if not root:
        call(app, "/api/v3/rootfolder", "POST", {"path": cfg["root"]})
        root = cfg["root"]
        out.append(f"root folder {root}")
    # qBittorrent
    clients = call(app, "/api/v3/downloadclient") or []
    import torrent2
    # (seedbox only: there is none on the Pi to add; the seedbox's client is set in the app itself)
    if not any(c.get("implementation") == "QBittorrent" for c in clients) and not torrent2.seedbox_only():
        host, _, port = QBIT_HOST.partition(":")
        dc = pick_schema(call(app, "/api/v3/downloadclient/schema"), "QBittorrent")
        dc.update(name="qBittorrent", enable=True, priority=1)
        set_fields(dc, {"host": host, "port": int(port or 8080), "useSsl": False,
                        "username": torrent2.QBIT_USER, "password": torrent2.QBIT_PASS,
                        cfg["cat_field"]: cfg["category"]})
        call(app, "/api/v3/downloadclient", "POST", dc)
        out.append("qBittorrent download client")
    else:
        bad = client_problem(clients, lambda: call(app, "/api/v3/tag"))
        if bad:
            out.append(bad)
    # Jackett indexers
    existing = call(app, "/api/v3/indexer") or []
    have_urls = {str(next((f.get("value") for f in i.get("fields") or [] if f.get("name") == "baseUrl"), ""))
                 .rstrip("/") for i in existing}
    if indexers:
        import torrent2
        schema = pick_schema(call(app, "/api/v3/indexer/schema"), "Torznab")
        added, failed, skipped = [], [], []
        cats = _jackett_top_categories()
        for iid, title in indexers.items():
            url = f"{JACKETT_URL}/api/v2.0/indexers/{iid}/results/torznab"
            if url.rstrip("/") in have_urls or url + "/" in have_urls:
                continue
            if cats.get(iid) and cfg["torznab"] not in cats[iid]:
                skipped.append(title)        # e.g. YTS has movies only: Sonarr's test would refuse it
                continue
            ix = json.loads(json.dumps(schema))
            ix.update(name=f"{title} (Jackett)", enableRss=True, enableAutomaticSearch=True,
                      enableInteractiveSearch=True, priority=25)
            if app in prefer_public_apps():
                ix["priority"] = (PRIVATE_PRIORITY if iid.lower() in KNOWN_PRIVATE
                                  or torrent2.is_private_indexer(iid) else PUBLIC_PRIORITY)
            set_fields(ix, {"baseUrl": url, "apiPath": "/api", "apiKey": torrent2.JACKETT_API_KEY})
            try:
                call(app, "/api/v3/indexer", "POST", ix, timeout=60)
                added.append(title)
            except ArrError as e:
                failed.append(title)
                print(f"[arrwl] {app}: indexer {title} not added: {e}")
        if added:
            out.append(f"indexers: {', '.join(added)}")
        if failed:
            out.append(f"⚠️ indexers its test refused: {', '.join(failed)}")
        if skipped:
            print(f"[arrwl] {app}: skipped (no {'TV' if cfg['torznab'] == 5000 else 'movies'}): {', '.join(skipped)}")
    elif not existing:
        out.append("⚠️ no indexers (Jackett not reachable from the bot?)")
    # Plex Watchlist import list
    if not plex_list(app):
        prof = pick_profile(call(app, "/api/v3/qualityprofile"), QUALITY_PROFILE)
        lst = pick_schema(call(app, "/api/v3/importlist/schema"), "PlexImport")
        lst.update(name="Plex Watchlist", qualityProfileId=prof["id"], rootFolderPath=root, **cfg["list"])
        set_fields(lst, {"accessToken": PLEX_TOKEN})
        call(app, "/api/v3/importlist", "POST", lst, timeout=60)
        out.append(f"Plex Watchlist list (profile {prof.get('name')})")
    return out


# =============================================================
# 🌐 public trackers first: indexer priorities
# =============================================================
def prefer_public_apps(raw: str | None = None) -> list[str]:
    raw = PREFER_PUBLIC_RAW if raw is None else raw.lower()
    if raw.strip() in ("", "off", "0", "false", "no", "none"):
        return []
    return [a for a in re.split(r"[,\s]+", raw) if a in APPS]


def wanted_priority(ix: dict, private_ids: set[str]) -> int | None:
    """The priority a Jackett indexer should have, or None to leave it alone (not Jackett, or
    Jackett's "all", which mixes public and private trackers)."""
    base = str(next((f.get("value") for f in ix.get("fields") or [] if f.get("name") == "baseUrl"), "") or "")
    m = _JACKETT_ID_RE.search(base)
    if not m or m.group(1).lower() == "all":
        return None
    iid = m.group(1).lower()
    return PRIVATE_PRIORITY if iid in KNOWN_PRIVATE or iid in private_ids else PUBLIC_PRIORITY


def prefer_public(app: str) -> list[str]:
    """Blocking. Set the Jackett indexers' priorities in one app. Returns what changed."""
    import torrent2
    if torrent2.refresh_configured_indexers(force=True) is None:
        raise ArrError("Jackett can't be read, so its private trackers aren't known: priorities left alone")
    private_ids = {i.lower() for i in torrent2._configured_cache.get("private") or ()}
    changed = []
    for ix in call(app, "/api/v3/indexer") or []:
        want = wanted_priority(ix, private_ids)
        if want is None or ix.get("priority") == want:
            continue
        old = ix.get("priority")
        ix["priority"] = want
        call(app, f"/api/v3/indexer/{ix['id']}?forceSave=true", "PUT", ix, timeout=60)
        changed.append(f"{ix.get('name')}: {old} → {want}")
    return changed


def _norm_flag(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (name or "").lower().removeprefix("g_"))


def freeleech_spec(schemas: list[dict]) -> dict:
    """The custom format condition "indexer flag is Freeleech", from the app's own schema
    (the flag's number differs between Sonarr and Radarr)."""
    spec = dict(pick_schema(schemas, "IndexerFlagSpecification"))
    fields = [dict(f) for f in spec.get("fields") or []]
    field = next((f for f in fields if f.get("name") == "value"), None)
    opt = next((o for o in (field or {}).get("selectOptions") or []
                if _norm_flag(o.get("name", "")) == "freeleech"), None)
    if field is None or opt is None:
        raise ArrError("this version has no Freeleech indexer flag")
    field["value"] = opt["value"]
    spec.update(name=FREELEECH_NAME, negate=False, required=True, fields=fields)
    for k in ("id", "infoLink", "presets"):
        spec.pop(k, None)
    return spec


def wanted_format_score(profile: dict, current: int) -> int | None:
    """The Freeleech score a quality profile should get, or None to leave it alone: a profile that
    upgrades by custom format score (cutoff above 0) would re-download files just to get a
    freeleech copy, and a non-zero score already there is someone's own choice."""
    if current not in (0, None):
        return None
    if profile.get("upgradeAllowed") and int(profile.get("cutoffFormatScore") or 0) > 0:
        return None
    return FREELEECH_SCORE


def prefer_freeleech(app: str) -> tuple[list[str], list[str]]:
    """Blocking. Make sure the Freeleech custom format exists in one app and scores in its quality
    profiles. Returns (what changed, profiles left alone because they upgrade by format score)."""
    changed, skipped = [], []
    fmt = next((f for f in call(app, "/api/v3/customformat") or []
                if (f.get("name") or "").strip().lower() == FREELEECH_NAME.lower()), None)
    if fmt is None:
        body = {"name": FREELEECH_NAME, "includeCustomFormatWhenRenaming": False,
                "specifications": [freeleech_spec(call(app, "/api/v3/customformat/schema") or [])]}
        fmt = call(app, "/api/v3/customformat", "POST", body)
        changed.append(f"custom format {FREELEECH_NAME} added")
    fid = fmt["id"]
    for p in call(app, "/api/v3/qualityprofile") or []:
        items = p.setdefault("formatItems", [])
        item = next((i for i in items if i.get("format") == fid), None)
        if item is None:
            item = {"format": fid, "name": FREELEECH_NAME, "score": 0}
            items.append(item)
        cur = item.get("score")
        if cur == FREELEECH_SCORE:
            continue
        want = wanted_format_score(p, cur)
        if want is None:
            if cur in (0, None):
                skipped.append(p.get("name") or str(p.get("id")))
            continue
        item["score"] = want
        call(app, f"/api/v3/qualityprofile/{p['id']}", "PUT", p, timeout=60)
        changed.append(f"{p.get('name')}: Freeleech score {cur or 0} → {want}")
    return changed, skipped


async def priority_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    lines = []
    st = load_state()
    told = set(st.get("freeleech_skipped_told") or [])
    for app in prefer_public_apps():
        try:
            changed = await asyncio.to_thread(prefer_public, app)
        except Exception as e:  # noqa: BLE001
            print(f"[arrwl] {app}: indexer priorities not set: {e}")
            changed = []
        if PREFER_FREELEECH:
            try:
                fl, skipped = await asyncio.to_thread(prefer_freeleech, app)
            except Exception as e:  # noqa: BLE001
                print(f"[arrwl] {app}: freeleech custom format not set: {e}")
                fl, skipped = [], []
            changed += fl
            new_skips = [s for s in skipped if f"{app}:{s}" not in told]
            if new_skips:
                told |= {f"{app}:{s}" for s in new_skips}
                changed.append("Freeleech score not set in " + ", ".join(new_skips)
                               + " (it upgrades by custom format score, so it could re-download files)")
        if changed:
            print(f"[arrwl] {app}: {changed}")
            lines.append(f"{APPS[app]['label']}: " + "; ".join(changed))
    if PREFER_FREELEECH and sorted(told) != sorted(st.get("freeleech_skipped_told") or []):
        st = load_state()
        st["freeleech_skipped_told"] = sorted(told)
        try:
            save_state(st)
        except OSError:
            pass
    if lines and OWNER_ID:
        try:
            await context.bot.send_message(
                OWNER_ID, "🌐 <b>Public trackers first, then PrivTracker freeleech</b>\n"
                + html.escape("\n".join(lines)), parse_mode="HTML")
        except TelegramError:
            pass


def setup_all() -> str:
    indexers, ierr = _jackett_indexers()
    lines = []
    cat = _qbit_categories(list(APPS.values()))
    if cat:
        lines.append(cat)
    for app, cfg in APPS.items():
        try:
            got = setup_app(app, indexers)
            added = [x for x in got if not x.startswith(("❌", "⚠️"))]
            warn = [x for x in got if x.startswith(("❌", "⚠️"))]
            lines.append(f"{cfg['label']}: " + ("added " + "; ".join(added) if added else
                                                ("already set up ✅" if not warn else "set up")))
            lines += [f"   {w}" for w in warn]
        except Exception as e:  # noqa: BLE001
            lines.append(f"{cfg['label']}: ❌ {e}")
    if ierr:
        lines.append(f"⚠️ Jackett: {ierr}")
    return "\n".join(lines)


# =============================================================
# 🔁 fast sync + "new from your watchlist" messages
# =============================================================
def sync_now() -> dict:
    """Ask each app to fetch its Plex list now. {app: '' | error}."""
    res = {}
    for app in APPS:
        try:
            lst = plex_list(app)
            if not lst:
                res[app] = "no Plex Watchlist list"
                continue
            # With definitionId the app syncs that one list now, skipping its 6 h minimum.
            call(app, "/api/v3/command", "POST", {"name": "ImportListSync", "definitionId": lst["id"]})
            res[app] = ""
        except ArrError as e:
            res[app] = str(e)
    return res


def new_items(app: str, items: list[dict], seen: list[int] | None) -> tuple[list[dict], list[int]]:
    """Titles not in `seen` (None = first look: nothing is new)."""
    ids = [int(i["id"]) for i in items if "id" in i]
    if seen is None:
        return [], ids
    old = set(seen)
    return [i for i in items if int(i.get("id", -1)) not in old], ids


async def check_new(bot) -> None:
    # ImportListSync is asynchronous. Give Radarr/Sonarr a short head start,
    # then announce newly added titles instead of holding the alert for 90s.
    await asyncio.sleep(15)
    st = load_state()
    lines = []
    for app, cfg in APPS.items():
        try:
            items = await asyncio.to_thread(call, app, cfg["items"])
        except ArrError:
            continue
        fresh, ids = new_items(app, items or [], st.get(f"seen_{app}"))
        st[f"seen_{app}"] = ids
        for it in fresh[:10]:
            year = f" ({it['year']})" if it.get("year") else ""
            lines.append(f"{cfg['label'].split()[0]} <b>{html.escape(it.get('title', '?'))}{year}</b>")
    save_state(st)
    if lines and OWNER_ID:
        await bot.send_message(OWNER_ID, "📌 <b>New in Radarr/Sonarr</b> (from your Plex watchlist or added there):\n"
                               + "\n".join(lines) + "\n<i>They're searching for it and send it to qBittorrent.</i>",
                               parse_mode="HTML")


async def sync_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    res = await asyncio.to_thread(sync_now)
    st = load_state()
    st["last_sync"], st["last_result"] = time.time(), res
    save_state(st)
    await check_new(context.bot)


def setup_failed(text: str) -> bool:
    """True when setup_all's text says an app or Jackett couldn't be reached or refused."""
    return "⚠️ Jackett: " in text or any(f"{cfg['label']}: ❌" in text for cfg in APPS.values())


async def setup_job(context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Once per start: add what's missing and tell the owner if anything changed. False = it (or its
    message) failed: tried again, and not kept as the last setup."""
    text = await asyncio.to_thread(setup_all)
    st = load_state()
    ok, sent = not setup_failed(text), True
    news = st.get("setup_unsent") or ""       # what an earlier try added, its message lost
    if text not in (st.get("last_setup"), st.get("setup_told")) and ("added" in text or "❌" in text):
        news = text
    if news and OWNER_ID:
        try:
            await context.bot.send_message(OWNER_ID, "📌 <b>Plex watchlist → Radarr/Sonarr</b>\n"
                                           + html.escape(news), parse_mode="HTML")
            st["setup_told"] = news
            st.pop("setup_unsent", None)
        except TelegramError as e:
            print(f"[arrwl] setup message failed: {e}")
            sent = False
            if "added" in news:
                st["setup_unsent"] = news
    if ok and sent:
        st["last_setup"] = text
        st.pop("setup_told", None)
    save_state(st)
    return ok and sent


# =============================================================
# 🎛 /plexwl
# =============================================================
def _is_owner(update: Update) -> bool:
    u = update.effective_user
    return bool(OWNER_ID) and u is not None and u.id == OWNER_ID


def status_text() -> str:
    st = load_state()
    lines = ["📌 <b>Plex watchlist → Radarr/Sonarr → qBittorrent</b>",
             f"Synced every {MINUTES} min" if MINUTES > 0 else "Fast sync off (the apps check every 6 h)"]
    for app, cfg in APPS.items():
        try:
            lst = plex_list(app)
            n = len(call(app, cfg["items"]) or [])
            q = call(app, "/api/v3/queue?pageSize=1") or {}
            lines.append(f"{cfg['label']}: " + ("✅ list on" if lst and lst.get(
                "enabled", lst.get("enableAutomaticAdd", True)) else "❌ no Plex Watchlist list")
                + f" · {n} titles · {q.get('totalRecords', 0)} downloading")
            bad = client_problem(call(app, "/api/v3/downloadclient") or [], lambda: call(app, "/api/v3/tag"))
            if bad:
                lines.append("   " + html.escape(bad))
        except ArrError as e:
            lines.append(f"{cfg['label']}: ❌ {html.escape(str(e)[:150])}")
    if st.get("last_sync"):
        lines.append(f"Last sync: {time.strftime('%d %b %H:%M', time.localtime(st['last_sync']))}")
    if st.get("last_setup"):
        lines.append(f"\n<i>Setup:</i>\n{html.escape(st['last_setup'])}")
    return "\n".join(lines)


KB = InlineKeyboardMarkup([[InlineKeyboardButton("🔄 Sync now", callback_data="aw:sync"),
                            InlineKeyboardButton("🛠 Run setup again", callback_data="aw:setup")]])


async def plexwl_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_owner(update):
        return
    text = await asyncio.to_thread(status_text)
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=KB)


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not _is_owner(update):
        await q.answer("Owner only", show_alert=True)
        return
    if q.data == "aw:sync":
        res = await asyncio.to_thread(sync_now)
        bad = {a: e for a, e in res.items() if e}
        await q.answer("Asked Radarr and Sonarr to sync" if not bad else
                       "; ".join(f"{a}: {e}"[:60] for a, e in bad.items()), show_alert=bool(bad))
        context.application.create_task(check_new(context.bot))
    elif q.data == "aw:setup":
        await q.answer("Setting up…")
        st = load_state()
        st["last_setup"] = await asyncio.to_thread(setup_all)
        save_state(st)
    else:
        await q.answer()
        return
    try:
        await q.edit_message_text(await asyncio.to_thread(status_text), parse_mode="HTML", reply_markup=KB)
    except TelegramError:
        pass


def register(app) -> None:
    app.add_handler(CallbackQueryHandler(on_callback, pattern=r"^aw:"))
    app.add_handler(CommandHandler(["plexwl", "plexwatchlist"], plexwl_cmd))
    if app.job_queue and prefer_public_apps():
        app.job_queue.run_repeating(priority_job, interval=PRIORITY_HOURS * 3600, first=75,
                                    name="arr_indexer_priority")
    if not (PLEX_TOKEN and app.job_queue):
        print("✅ /plexwl registered  (no setup: needs PLEX_TOKEN)")
        return
    freezeguard.run_at_start(app.job_queue, setup_job, when=45, name="arr_watchlist_setup")
    if MINUTES > 0:
        app.job_queue.run_repeating(sync_job, interval=MINUTES * 60, first=120, name="arr_watchlist_sync")
    print(f"✅ /plexwl registered  (Plex watchlist via Radarr/Sonarr, sync every {MINUTES} min)")
