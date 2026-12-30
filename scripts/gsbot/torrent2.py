"""
Torrent Module — Pi 4 edition
=================================================================
- Jackett search (JSON API)
- Sorts results by seeders (desc), with quality + title-match boost
- Interactive Telegram selection with Cancel
- Sends chosen torrent/magnet to qBittorrent's Web API
- /trtest command verifies Jackett + qBittorrent wiring

All secrets/hosts read from environment variables.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
import base64
import hashlib
import concurrent.futures
import time
import html
import http.cookiejar
import json
import os
import re
import secrets
import urllib.error
import urllib.parse
import urllib.request

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
import media_profile as mp
import features
from telegram.error import BadRequest, RetryAfter, TelegramError
from telegram.ext import (
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    filters,
)

# =============================================================
# 🔑 CONFIG — all via environment variables
# =============================================================
def _env(name: str, default: str = "") -> str:
    v = os.environ.get(name, default)
    return v.strip() if isinstance(v, str) else v

# Jackett
JACKETT_HOST     = _env("JACKETT_HOST", "http://127.0.0.1:9117").rstrip("/")
JACKETT_API_KEY  = _env("JACKETT_API_KEY", "")
# Primary indexer(s) to try first. Comma-separated list also OK.
# NOTE: "all" makes Jackett fan out to every configured indexer and wait
# for the slowest one to respond (or time out) before returning anything —
# on a flaky connection that means a single dead/slow tracker can make
# every search hang for the full JACKETT_TIMEOUT and return 0 results.
# Prefer a single fast indexer here (e.g. "yts" or "1337x") and let
# JACKETT_FALLBACK_INDEXERS below cover the rest.
JACKETT_INDEXERS = _env("JACKETT_INDEXERS", "1337x")
# Fallback indexer chain, tried in order if the primary returns 0 results.
JACKETT_FALLBACK = [
    s.strip() for s in _env(
        "JACKETT_FALLBACK_INDEXERS", "yts,kickasstorrents.to,thepiratebay,TheRARBG"
    ).split(",")
    if s.strip()
]
# Per-indexer timeout. A manual `curl` test against this Jackett instance
# measured a legitimate (non-hanging) search taking ~40.8s to respond —
# the old 20s default was cutting indexers off before they had a chance to
# actually answer, which looks identical to a "network/timeout" failure in
# the logs but is really just "this indexer/tracker is slow, not dead".
# Bumped comfortably above that measured 40.8s so slow-but-working
# indexers get a fair chance, while still bounding the worst case (the
# chain walks to the next indexer as soon as one truly fails/times out, so
# a single slow indexer doesn't multiply this delay across the whole
# fallback chain unless every one of them is actually this slow).
SEARCH_TIMEOUT   = int(_env("JACKETT_TIMEOUT") or "50")   # an empty line in .env (as .env.example has) means the default
# Results shown per page in /dl (pagination — Next/Prev buttons page through
# the full result set instead of only ever showing the first 8).
PAGE_SIZE        = int(_env("DL_MAX_RESULTS", "8"))
# Hard cap on how many results we keep in memory per search (across all
# pages). Jackett can return 50-150+ raw results per indexer; keeping all of
# them after filtering is unnecessary and wastes RAM on a Pi 4. 40 results
# = 5 pages at the default page size, which is plenty.
MAX_TOTAL_RESULTS = int(_env("DL_MAX_TOTAL_RESULTS", "40"))
# Hide low-health torrents from selection list (default: hide 0-seed results).
DL_MIN_SEEDERS   = int(_env("DL_MIN_SEEDERS", "10"))
# Private indexers logged in via /trackers (or the Jackett UI) are searched
# automatically on top of the indexers above. "off" disables that.
DL_PRIVATE_INDEXERS = _env("DL_PRIVATE_INDEXERS", "on").lower() not in ("0", "off", "false", "no")
# Audiobooks (/ab): Jackett categories + where qBittorrent saves them.
AB_CATEGORIES = [c.strip() for c in _env("AB_CATEGORIES", "3030").split(",") if c.strip()]
AB_MIN_SEEDERS = int(_env("AB_MIN_SEEDERS", "1"))

# Bump this any time _jackett_search_one()'s request params change. Printed
# at startup (see register()) and on every search request so it's obvious
# from the logs whether a deployed bot process is actually running this
# build or a stale one from before a fix was pulled (e.g. after `git pull`
# without restarting the systemd service / tmux session).
TORRENT2_BUILD_TAG = "2026-12-15-fl-folders"

# qBittorrent (runs in a container on the Pi 4)
QBIT_URL         = _env("QBIT_URL", "http://127.0.0.1:8080").rstrip("/")
QBIT_USER        = _env("QBIT_USER", "")
QBIT_PASS        = _env("QBIT_PASS", "")
QBIT_CATEGORY    = _env("QBIT_CATEGORY", "tg_bot")  # bot-managed downloads category
# Tag put on every torrent the bot adds, so 🔎 Filter can find them even after
# they're moved to another category. Set to empty to stop tagging.
QBIT_TAG         = _env("QBIT_TAG", "tg-bot")
QBIT_SAVE_PATH   = _env("QBIT_SAVE_PATH", "")       # fallback/default in-container path
QBIT_MOVIES_PATH = _env("QBIT_MOVIES_PATH", "/movies_downloads")
QBIT_SHOWS_PATH  = _env("QBIT_SHOWS_PATH", "/shows_downloads")
QBIT_AUDIOBOOKS_PATH = _env("QBIT_AUDIOBOOKS_PATH", "/downloads/audiobooks")
QBIT_PAUSED      = _env("QBIT_PAUSED", "false").lower() in ("1", "true", "yes")
QBIT_TIMEOUT     = int(_env("QBIT_TIMEOUT", "20"))
# QBIT_OFFSITE=on: new downloads go to the offsite box's qBittorrent (login from scripts/offsite/offsite.env),
# under the category sb-movies / sb-shows / sb-audiobooks / sb-other; the offsite box sync copies them home.
QBIT_OFFSITE     = _env("QBIT_OFFSITE", "off").lower() in ("1", "on", "true", "yes")
# With the offsite box on, every /dl or 🏹 Hunt grab asks first: copy it to the Pi, or only seed it on the
# offsite box (category DL_SEED_CATEGORY, which must be in OFFSITE_SEED_ONLY in offsite.env).
# DL_ASK_COPY=off skips the question: /dl grabs copy, Hunt grabs only seed (as before).
DL_ASK_COPY      = _env("DL_ASK_COPY", "on").lower() not in ("0", "off", "false", "no")
DL_SEED_CATEGORY = _env("DL_SEED_CATEGORY", "seed") or "seed"
OFFSITE_ENV      = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "offsite", "offsite.env")

# Optional: keyword block-list for the title filter (comma-separated)
DL_BLOCK_WORDS   = [w.strip().lower() for w in _env("DL_BLOCK_WORDS", "").split(",") if w.strip()]
# Safety defaults to avoid adult-content false positives on short queries.
DL_ADULT_BLOCK_WORDS = [
    w.strip().lower()
    for w in _env(
        "DL_ADULT_BLOCK_WORDS",
        "porn,xxx,onlyfans,brazzers,blowjob,hardcore,camgirl,nsfw",
    ).split(",")
    if w.strip()
]


# =============================================================
# 🌐 SIMPLE HTTP HELPERS (no extra deps)
# =============================================================
def _http_request(
    url: str,
    *,
    method: str = "GET",
    data: bytes | None = None,
    headers: dict | None = None,
    timeout: int = 15,
) -> tuple[int, dict, bytes]:
    """Return (status_code, response_headers, body_bytes). Never raises on HTTP errors."""
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("User-Agent", "DevOpsBot/2.0")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, _headers_to_dict(resp.headers), resp.read()
    except urllib.error.HTTPError as e:
        try:
            body = e.read()
        except Exception:
            body = b""
        return e.code, _headers_to_dict(e.headers or {}), body
    except Exception as e:
        return 0, {}, f"__ERR__{type(e).__name__}__{e}".encode()


def _headers_to_dict(headers) -> dict:
    """Convert an http.client.HTTPMessage (or similar) to a plain dict,
    preserving repeated headers (e.g. multiple Set-Cookie lines) by
    joining them with a comma so callers doing substring/regex checks
    still see every value instead of only the last one."""
    out: dict[str, str] = {}
    try:
        items = headers.items()
    except AttributeError:
        items = dict(headers).items()
    for k, v in items:
        if k in out:
            out[k] = out[k] + ", " + v
        else:
            out[k] = v
    return out


def _http_get_text(url: str, timeout: int = 15) -> str:
    status, _, body = _http_request(url, timeout=timeout)
    if status == 0:
        return body.decode("utf-8", errors="replace")
    return body.decode("utf-8", errors="replace")


# =============================================================
# 🔎 JACKETT SEARCH
# =============================================================
def _torznab_url(indexer: str, **params) -> str:
    q = {"apikey": JACKETT_API_KEY, **params}
    return (f"{JACKETT_HOST}/api/v2.0/indexers/{urllib.parse.quote(indexer)}"
            f"/results/torznab/api?" + urllib.parse.urlencode(q))


def _torznab_error(text: str) -> tuple[str, str] | None:
    """Torznab reports errors as HTTP 200 + <error code=".." description=".."/>."""
    m = re.search(r'<error\s+code="(\d+)"\s+description="([^"]*)"', text or "")
    return (m.group(1), html.unescape(m.group(2))) if m else None


def jackett_ping() -> tuple[bool, str]:
    """Connectivity + API-key check (doesn't hit any tracker).

    Uses the Torznab caps endpoint of the "all" aggregate indexer, which is
    API-key authenticated. (The old check used /api/v2.0/server/config —
    an admin-UI endpoint that ignores the API key and redirects to
    /UI/Login, which answers HTTP 400. That made /trtest report a failure
    even when everything was fine.)"""
    if not JACKETT_API_KEY:
        return False, "JACKETT_API_KEY is empty"
    status, _, body = _http_request(_torznab_url("all", t="caps"), timeout=10)
    text = body.decode("utf-8", errors="replace")
    if status == 0:
        return False, f"unreachable at {JACKETT_HOST} ({text.replace('__ERR__', '')[:120]})"
    err = _torznab_error(text)
    if err:
        code, desc = err
        if code == "100":
            return False, "API key rejected — copy it from the top-right of the Jackett UI"
        return False, f"Jackett error {code}: {desc}"
    if status >= 400:
        return False, f"HTTP {status}: {text[:120]}"
    if "<caps" not in text:
        return False, f"unexpected reply (HTTP {status}) — is JACKETT_HOST really Jackett?"
    return True, "API key OK"


# Configured-indexer cache: lets searches skip IDs that aren't set up in
# Jackett (those answer 404 "Indexer is not configured" / 500 "Unknown
# indexer" — wasted requests on every /dl).
_CONFIGURED_TTL = 600
_configured_cache: dict = {"ts": 0.0, "ids": None, "titles": {}, "private": set()}


def fetch_configured_indexers() -> tuple[set[str] | None, dict[str, str], str]:
    """Return (configured_ids, {id: title}, error). ids is None on failure."""
    if not JACKETT_API_KEY:
        return None, {}, "JACKETT_API_KEY is empty"
    status, _, body = _http_request(_torznab_url("all", t="indexers", configured="true"), timeout=15)
    text = body.decode("utf-8", errors="replace")
    if status == 0 or status >= 400:
        return None, {}, f"HTTP {status}"
    err = _torznab_error(text)
    if err:
        return None, {}, f"Jackett error {err[0]}: {err[1]}"
    ids: set[str] = set()
    titles: dict[str, str] = {}
    private: set[str] = set()
    for m in re.finditer(r'<indexer\s+id="([^"]+)"[^>]*>(.*?)</indexer>', text, re.S):
        iid, block = m.group(1), m.group(2)
        ids.add(iid)
        t = re.search(r"<title>([^<]*)</title>", block)
        titles[iid] = html.unescape(t.group(1)) if t else iid
        ty = re.search(r"<type>([^<]*)</type>", block)
        if ty and ty.group(1).strip().lower() in ("private", "semi-private"):
            private.add(iid)
    _configured_cache["private"] = private
    return ids, titles, ""


def refresh_configured_indexers(force: bool = False) -> set[str] | None:
    """Blocking (call via asyncio.to_thread). Cached for 10 minutes."""
    now = time.time()
    if not force and _configured_cache["ids"] is not None and now - _configured_cache["ts"] < _CONFIGURED_TTL:
        return _configured_cache["ids"]
    ids, titles, err = fetch_configured_indexers()
    if ids is not None:
        _configured_cache.update(ts=now, ids=ids, titles=titles)
        if force:
            print(f"[jackett] {len(ids)} indexer(s) configured, private: "
                  f"{sorted(_configured_cache['private']) or 'none'}")
    elif err:
        print(f"[jackett] could not list configured indexers: {err}")
    return _configured_cache["ids"]


def _jackett_search_one(indexer: str, query: str,
                        categories: list[str] | None = None) -> tuple[int, list[dict], str]:
    """Search a single Jackett indexer (or 'all'). Returns (status, results, error).

    IMPORTANT: this hits Jackett's plain JSON API
    (`/api/v2.0/indexers/{id}/results`), NOT the Torznab endpoint
    (`/api/v2.0/indexers/{id}/results/torznab/api`). Per Jackett's own
    ResultsController.Results() source, the JSON endpoint only reads a
    `query=` parameter (plus imdbid/tmdbid/tvdbid/tvmazeid) — it has no
    concept of Torznab's `t=` and `q=` parameters at all. Sending `q=` (as
    this used to) is silently ignored, which made every search effectively
    keywordless: Jackett just returned each indexer's cached "recent
    uploads" list regardless of what was searched for. That's the real
    reason every single indexer — not just YTS — was seen returning
    unrelated results for a query like "ubuntu"."""
    params = [("apikey", JACKETT_API_KEY), ("query", query)]
    params += [("Category[]", c) for c in categories or []]
    url = (
        f"{JACKETT_HOST}/api/v2.0/indexers/{indexer}/results?"
        + urllib.parse.urlencode(params)
    )
    # Debug visibility: log the exact request params (apikey redacted) so it's
    # obvious from the logs whether this build is actually sending `query=`
    # (current/fixed) or the old `t=`/`q=` — e.g. if the deployed bot process
    # hasn't been restarted since pulling this fix, the logs would otherwise
    # look identical either way.
    print(f"[jackett] → {indexer}: GET .../results?query={query!r} "
          f"(build={TORRENT2_BUILD_TAG})")

    status, _, body = _http_request(url, timeout=SEARCH_TIMEOUT)
    text = body.decode("utf-8", errors="replace")

    if status == 0:
        return 0, [], f"network/timeout: {text[:160]}"
    if status == 404 and "not configured" in text.lower():
        return status, [], "not configured in Jackett (add it in the Jackett UI)"
    if status == 500 and "unknown indexer" in text.lower():
        return status, [], "unknown indexer ID (check spelling in JACKETT_INDEXERS)"
    if status in (401, 403):
        return status, [], "API key rejected"
    if status >= 400:
        return status, [], f"HTTP {status}: {text[:160]}"

    try:
        data = json.loads(text)
    except Exception as e:
        return status, [], f"json parse error: {e}"

    results = []
    for item in data.get("Results", []):
        guid = item.get("Guid") or ""
        link = item.get("Link") or ""
        magnet = guid if str(guid).startswith("magnet") else ""
        # Some indexers put magnet in MagnetUri
        magnet = magnet or (item.get("MagnetUri") or "")

        try:
            seeders = int(item.get("Seeders") or 0)
        except (TypeError, ValueError):
            seeders = 0
        try:
            peers = int(item.get("Peers") or 0)
        except (TypeError, ValueError):
            peers = 0
        try:
            size = int(item.get("Size") or 0)
        except (TypeError, ValueError):
            size = 0

        results.append({
            "title":   item.get("Title") or "Unknown",
            "size":    size,
            "seeders": seeders,
            "peers":   peers,
            # Keep both so selection logic can prefer direct .torrent links
            # (faster/safer add on some setups) and fall back to magnet.
            "url":     magnet or link,
            "link":    link,
            "magnet":  magnet,
            "tracker": item.get("Tracker") or indexer,
            "tracker_id": (item.get("TrackerId") or indexer).lower(),
            "private": (item.get("TrackerType") or "").lower() in ("private", "semi-private")
            or is_private_indexer(item.get("TrackerId") or indexer),
            "published": _published_ts(item.get("PublishDate")),
            # 0 = freeleech (the download doesn't count against your ratio), 0.5 = half, 1 = normal.
            "dl_factor": _volume_factor(item.get("DownloadVolumeFactor")),
            "ul_factor": _volume_factor(item.get("UploadVolumeFactor")),
            "categories": _int_list(item.get("Category")),
        })
    return status, results, ""


def _volume_factor(value) -> float | None:
    """Jackett's Download/UploadVolumeFactor → float, None when missing or not a number."""
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _int_list(value) -> list[int]:
    out = []
    for v in value if isinstance(value, list) else []:
        try:
            out.append(int(v))
        except (TypeError, ValueError):
            pass
    return out


def _published_ts(value) -> float:
    """Jackett's PublishDate (ISO 8601) → unix time; 0 when missing/unparseable."""
    if not value:
        return 0.0
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _age(ts: float) -> str:
    if not ts:
        return ""
    d = max(0, time.time() - ts)
    if d < 3600:
        return f"{int(d // 60)}m ago"
    if d < 86400:
        return f"{int(d // 3600)}h ago"
    if d < 86400 * 60:
        return f"{int(d // 86400)}d ago"
    if d < 86400 * 730:
        return f"{int(d // (86400 * 30))}mo ago"
    return f"{int(d // (86400 * 365))}y ago"


def _results_match_query(results: list[dict], query_words: list[str]) -> bool:
    """True if at least one result's title actually contains every word of
    the search query. Some Jackett indexer definitions (YTS's has been seen
    doing this) silently ignore the free-text `q=` parameter for certain
    feed modes and just return their latest/trending catalog regardless of
    what was searched for. If we treated that catalog dump as a "hit" we'd
    stop walking the fallback chain and show the user a pile of completely
    unrelated torrents instead of continuing on to an indexer that actually
    searches. This check lets us tell the difference."""
    if not query_words:
        return True
    for r in results:
        title_words = _normalize_words(r.get("title", ""))
        if all(w in title_words for w in query_words):
            return True
    return False


def _magnet_btih(url: str) -> str:
    """Extract BTIH hash from a magnet URL (empty string if unavailable)."""
    if not url or not url.startswith("magnet:?"):
        return ""
    try:
        parsed = urllib.parse.urlparse(url)
        qs = urllib.parse.parse_qs(parsed.query)
        xt_vals = qs.get("xt", [])
        for xt in xt_vals:
            low = str(xt).lower()
            marker = "urn:btih:"
            if marker in low:
                return low.split(marker, 1)[1]
    except Exception:
        return ""
    return ""


def _result_dedupe_key(r: dict) -> str:
    """Stable key to merge same torrent seen across multiple indexers."""
    magnet = r.get("magnet") or ""
    btih = _magnet_btih(magnet)
    if btih:
        return f"btih:{btih}"
    link = (r.get("link") or r.get("url") or "").strip().lower()
    if link:
        return f"link:{link}"
    return "title:" + (r.get("title") or "").strip().lower()


def configured_chain() -> list[str]:
    """Primary indexers followed by the fallback list, de-duplicated —
    exactly as configured in the env (no filtering)."""
    primary = [s.strip() for s in JACKETT_INDEXERS.split(",") if s.strip()] or ["all"]
    chain: list[str] = []
    seen: set[str] = set()
    for ind in primary + JACKETT_FALLBACK:
        if ind and ind not in seen:
            chain.append(ind)
            seen.add(ind)
    return chain


def indexer_chain() -> list[str]:
    """configured_chain() minus indexers Jackett reports as not set up
    (uses the cached list; unfiltered if it was never fetched). Falls back
    to "all" if nothing in the chain is configured."""
    chain = configured_chain()
    ids = _configured_cache["ids"]
    if not ids:
        return chain
    usable = [i for i in chain if i == "all" or i in ids]
    if DL_PRIVATE_INDEXERS and "all" not in usable:
        usable += sorted(i for i in _configured_cache.get("private") or () if i in ids and i not in usable)
    return usable or ["all"]


def is_private_indexer(ind: str) -> bool:
    return ind in (_configured_cache.get("private") or ())


# How private indexers are named in result lists and download messages. Others use Jackett's title.
PRIVATE_NAMES = {"privindex": "PrivIndex", "bookindex": "BookIndex"}


def indexer_name(ind: str) -> str:
    """Display name of a Jackett indexer id ("privindex" -> "PrivIndex")."""
    return PRIVATE_NAMES.get(ind) or (_configured_cache.get("titles") or {}).get(ind) or ind


def source_name(r: dict) -> str:
    """The private indexer a result comes from ("PrivIndex"), or "" for public results."""
    if not r.get("private"):
        return ""
    tid = (r.get("tracker_id") or "").lower()
    return PRIVATE_NAMES.get(tid) or r.get("tracker") or indexer_name(tid) or "private indexer"


def source_badge(r: dict) -> str:
    """HTML tag that marks a private-indexer result, e.g. "🔐 <b><u>PrivIndex</u></b>"."""
    name = source_name(r)
    return f"🔐 <b><u>{html.escape(name)}</u></b>" if name else ""


def _accept_results(ind: str, query: str, results: list[dict],
                    must_words: list[str] | None = None) -> list[dict]:
    """Keep only results whose title contains every word of the query
    (indexers sometimes ignore the query and return their 'recent' feed).
    `must_words` overrides the words taken from the query — season-pack
    searches pass just the show title so "S03" / "Season 3" tokens don't
    reject otherwise-relevant titles before the season filter runs."""
    query_words = must_words if must_words is not None else _normalize_words(query)
    if not results:
        return []
    if not query_words:
        return results
    matched = [
        r for r in results
        if all(w in _normalize_words(r.get("title", "")) for w in query_words)
    ]
    if matched:
        print(f"[jackett] {ind}: accepted {len(matched)}/{len(results)} result(s) for {query!r}")
    else:
        sample_titles = "; ".join(r.get("title", "?") for r in results[:3])
        print(f"[jackett] {ind}: got {len(results)} result(s) but none "
              f"matched the query {query!r} — sample titles: {sample_titles}")
    return matched


def jackett_search(query: str) -> list[dict]:
    """Synchronous search over primary + fallback indexers (used by /trtest
    and diag.py). The interactive /dl flow uses the parallel
    `JackettSearch` below instead."""
    if not JACKETT_API_KEY:
        print("[jackett] missing JACKETT_API_KEY")
        return []

    last_error = ""
    aggregated: list[dict] = []
    for ind in indexer_chain():
        _status, results, err = _jackett_search_one(ind, query)
        aggregated.extend(_accept_results(ind, query, results))
        if err:
            last_error = err
            print(f"[jackett] {ind}: {err}")

    if not aggregated and last_error:
        print(f"[jackett] all indexers in chain exhausted. Last error: {last_error}")
    return merge_results(aggregated)


def merge_results(aggregated: list[dict], verbose: bool = True) -> list[dict]:
    """Deduplicate the same torrent seen on several indexers, keeping the
    copy with the best (seeders, peers, size) score."""
    if not aggregated:
        return []
    merged: dict[str, dict] = {}
    for r in aggregated:
        key = _result_dedupe_key(r)
        cur = merged.get(key)
        if cur is None:
            merged[key] = r
            continue
        cur_score = (int(cur.get("seeders", 0) or 0), int(cur.get("peers", 0) or 0), int(cur.get("size", 0) or 0))
        new_score = (int(r.get("seeders", 0) or 0), int(r.get("peers", 0) or 0), int(r.get("size", 0) or 0))
        if new_score > cur_score:
            merged[key] = r

    if verbose:
        print(f"[jackett] aggregated {len(aggregated)} raw result(s) -> {len(merged)} deduplicated")
    return list(merged.values())


async def async_search(query: str) -> list[dict]:
    return await asyncio.to_thread(jackett_search, query)


# Dedicated pool so a slow Jackett fan-out never starves the default
# executor that qBittorrent / other asyncio.to_thread calls share (on a Pi 4
# the default pool is only cpu_count+4 = 8 threads).
_JACKETT_POOL = concurrent.futures.ThreadPoolExecutor(
    max_workers=int(_env("JACKETT_MAX_PARALLEL", "12")), thread_name_prefix="jackett")


class JackettSearch:
    """Parallel, observable Jackett search.

    Fires one request per (indexer x query) concurrently instead of walking
    the chain one indexer at a time — with a 50s per-indexer timeout the old
    sequential walk could take several minutes when a couple of indexers
    were slow. Progress is exposed via `status` / `results_so_far()` so the
    /dl heartbeat can render live feedback, and the caller can stop early
    (`stop()`) to use whatever has arrived so far.
    """

    def __init__(self, queries: list[str], must_words: list[str] | None = None,
                 categories: list[str] | None = None):
        self.queries = [q for q in dict.fromkeys(queries) if q]
        self.must_words = must_words
        self.categories = categories
        self.indexers = indexer_chain()
        # status[indexer] = "pending" | "ok" | "empty" | "error"
        self.status: dict[str, str] = {ind: "pending" for ind in self.indexers}
        self.counts: dict[str, int] = {ind: 0 for ind in self.indexers}   # different torrents per site
        self._keys: dict[str, set[str]] = {}
        self._remaining: dict[str, int] = {ind: len(self.queries) for ind in self.indexers}
        self._errors: dict[str, str] = {}
        self.timings: dict[str, float] = {}
        self._raw: list[dict] = []
        self._tasks: list[asyncio.Task] = []
        self.started_at = 0.0

    async def _one(self, ind: str, query: str) -> None:
        try:
            loop = asyncio.get_running_loop()
            _status, results, err = await loop.run_in_executor(
                _JACKETT_POOL, _jackett_search_one, ind, query, self.categories)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # defensive
            results, err = [], repr(e)
        accepted = _accept_results(ind, query, results, self.must_words)
        self._raw.extend(accepted)
        keys = self._keys.setdefault(ind, set())      # two queries (S02, Season 2) find the same ones
        keys.update(_result_dedupe_key(r) for r in accepted)
        self.counts[ind] = len(keys)
        if err:
            self._errors[ind] = err
            print(f"[jackett] {ind}: {err}")
        self._remaining[ind] -= 1
        if self._remaining[ind] <= 0:
            self.timings[ind] = asyncio.get_running_loop().time() - self.started_at
            if self.counts[ind]:
                self.status[ind] = "ok"
            elif ind in self._errors:
                self.status[ind] = "error"
            else:
                self.status[ind] = "empty"

    def start(self) -> None:
        loop = asyncio.get_running_loop()
        self.started_at = loop.time()
        for ind in self.indexers:
            for q in self.queries:
                self._tasks.append(asyncio.create_task(self._one(ind, q)))

    @property
    def done(self) -> bool:
        return all(t.done() for t in self._tasks)

    @property
    def elapsed(self) -> int:
        return int(asyncio.get_running_loop().time() - self.started_at)

    async def wait(self, timeout: float) -> None:
        pending = [t for t in self._tasks if not t.done()]
        if pending:
            await asyncio.wait(pending, timeout=timeout)

    def stop(self) -> None:
        """Abandon outstanding requests. The worker threads finish on their
        own (urllib can't be interrupted) but their results are ignored."""
        for t in self._tasks:
            if not t.done():
                t.cancel()

    @property
    def errors(self) -> dict[str, str]:
        return dict(self._errors)

    def results_so_far(self) -> list[dict]:
        return merge_results(list(self._raw), verbose=False)


# =============================================================
# 🐳 QBITTORRENT CLIENT (Web API v2)
# =============================================================
class QbitError(Exception):
    pass


class QbitClient:
    """Tiny qBittorrent Web API client using urllib. Uses a real
    http.cookiejar so the SID cookie is captured/replayed exactly the way
    a browser would, instead of hand-parsing the Set-Cookie header (which
    proved unreliable — some proxies/qBit builds don't expose it to urllib
    the way a manual regex expects, leading to "no session cookie" errors
    even though the login itself succeeded)."""

    def __init__(self, base_url: str, user: str, password: str, timeout: int = 20):
        self.base = base_url.rstrip("/")
        self.user = user
        self.password = password
        self.timeout = timeout
        self._cookie_jar = http.cookiejar.CookieJar()
        self._opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self._cookie_jar)
        )
        self._logged_in = False

    # ---- low-level ----
    def _request(self, path: str, *, method: str = "GET",
                 form: dict | None = None,
                 multipart: list | None = None) -> tuple[int, bytes]:
        url = f"{self.base}{path}"
        headers = {
            "User-Agent": "DevOpsBot/2.0",
            "Referer": self.base,                   # required by qBit Web API
            "Origin":  self.base,
        }

        data: bytes | None = None
        if multipart is not None:
            boundary = "----qbitform" + secrets.token_hex(8)
            headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
            data = _build_multipart(multipart, boundary)
        elif form is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            data = urllib.parse.urlencode(form).encode()

        req = urllib.request.Request(url, data=data, method=method)
        for k, v in headers.items():
            req.add_header(k, v)

        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as e:
            try:
                body = e.read()
            except Exception:
                body = b""
            return e.code, body
        except Exception as e:
            return 0, f"__ERR__{type(e).__name__}__{e}".encode()

    # ---- public ----
    def login(self) -> None:
        if not self.user or not self.password:
            raise QbitError("QBIT_USER / QBIT_PASS not configured")
        self._logged_in = False
        status, body = self._request(
            "/api/v2/auth/login",
            method="POST",
            form={"username": self.user, "password": self.password},
        )
        if status == 0:
            raise QbitError(f"qBit unreachable at {self.base}: {body[:200].decode(errors='replace')}")
        text = body.decode("utf-8", errors="replace").strip()
        # qBittorrent Web API v2 (< 5.x)  → 200 + body "Ok."
        # qBittorrent Web API v2 (>= 5.x) → 204 + empty body (no content, still a success)
        # See: https://github.com/qbittorrent/qBittorrent/wiki/WebUI-API
        login_ok = status == 204 or (status == 200 and text.lower() == "ok.")
        if not login_ok:
            raise QbitError(f"qBit login failed (HTTP {status}): {text[:200]}")
        # The cookie jar captures the SID automatically via HTTPCookieProcessor.
        # Warn (but don't hard-fail) if qBit didn't actually set one — some
        # WebUI configs (e.g. "Bypass authentication for localhost") don't
        # issue a SID at all and every request just works unauthenticated.
        if not any(c.name == "SID" for c in self._cookie_jar):
            print("[qbit] login succeeded but no SID cookie was set by the "
                  "server (WebUI may have auth bypass enabled) — continuing")
        self._logged_in = True

    def _ensure_login(self) -> None:
        if self._logged_in:
            return
        self.login()

    def version(self) -> str:
        self._ensure_login()
        status, body = self._request("/api/v2/app/version")
        if status == 403:
            self._logged_in = False
            self.login()
            status, body = self._request("/api/v2/app/version")
        if not (200 <= status < 300):
            raise QbitError(f"version check failed (HTTP {status})")
        return body.decode("utf-8", errors="replace").strip()

    def add(
        self,
        urls: list[str],
        *,
        category: str = "",
        save_path: str = "",
        paused: bool = False,
        torrent_file: bytes | None = None,
        tags: tuple | list = (),
    ) -> dict:
        """Add one or more URLs/magnets via multipart form.

        Returns a normalized result dict:
          - state: "added" | "pending" | "unknown"
          - success_count / pending_count / failure_count
          - added_torrent_ids: list[str]
          - raw: raw response text (for debugging)
        """
        self._ensure_login()

        fields: list = []
        if torrent_file:
            fields.append(("torrents", ("bot.torrent", torrent_file, "application/x-bittorrent")))
        if urls:
            fields.append(("urls", "\n".join(urls)))
        if category:
            fields.append(("category", category))
        if save_path:
            fields.append(("savepath", save_path))
        all_tags = [x for x in (QBIT_TAG, *tags) if x]
        if all_tags:
            fields.append(("tags", ",".join(all_tags)))
        fields.append(("paused", "true" if paused else "false"))   # qBit < 5
        fields.append(("stopped", "true" if paused else "false"))  # qBit >= 5
        fields.append(("autoTMM", "false"))

        status, body = self._request(
            "/api/v2/torrents/add",
            method="POST",
            multipart=fields,
        )

        if status == 403:
            # session likely expired
            self._logged_in = False
            self.login()
            status, body = self._request(
                "/api/v2/torrents/add",
                method="POST",
                multipart=fields,
            )

        text = body.decode("utf-8", errors="replace").strip()
        # qBit responds with HTTP 200 + "Ok." on older versions; some 5.x
        # versions reply 200/204 with an empty body. Treat any 2xx as transport-success,
        # then inspect body for semantic result when available.
        if not (200 <= status < 300):
            raise QbitError(f"add failed (HTTP {status}): {text[:200]}")
        lowered = text.lower().strip()
        if lowered in ("fails.", "fail", "error"):
            raise QbitError(f"add rejected by qBit: {text[:200]}")

        result = {
            "state": "unknown",
            "success_count": 0,
            "pending_count": 0,
            "failure_count": 0,
            "added_torrent_ids": [],
            "raw": text,
        }

        # Newer qBit builds may reply with JSON counters, e.g.:
        # {"added_torrent_ids":[],"failure_count":0,"pending_count":1,"success_count":0}
        if text.startswith("{"):
            try:
                payload = json.loads(text)
                success_count = int(payload.get("success_count", 0) or 0)
                pending_count = int(payload.get("pending_count", 0) or 0)
                failure_count = int(payload.get("failure_count", 0) or 0)
                added_ids = payload.get("added_torrent_ids") or []
                if not isinstance(added_ids, list):
                    added_ids = []

                result.update({
                    "success_count": success_count,
                    "pending_count": pending_count,
                    "failure_count": failure_count,
                    "added_torrent_ids": [str(x) for x in added_ids],
                })

                if failure_count > 0:
                    raise QbitError(f"add rejected by qBit (failure_count={failure_count}): {text[:200]}")
                if success_count > 0 or added_ids:
                    result["state"] = "added"
                elif pending_count > 0:
                    result["state"] = "pending"
                else:
                    result["state"] = "unknown"

                print(f"[qbit] add response: {text[:200]}")
                return result
            except QbitError:
                raise
            except Exception:
                # Fall through to legacy handling below.
                pass

        # Legacy/short responses ("Ok." or empty body)
        if lowered in ("ok.", ""):
            result["state"] = "added"
            return result

        # Unknown text body on 2xx: log and treat as non-fatal unknown.
        print(f"[qbit] add response: {text[:200]}")
        return result

    def info(self, hashes: list[str]) -> list[dict]:
        """torrents/info for specific info-hashes (lower-case hex)."""
        self._ensure_login()
        path = "/api/v2/torrents/info?" + urllib.parse.urlencode({"hashes": "|".join(hashes)})
        status, body = self._request(path)
        if status == 403:
            self._logged_in = False
            self.login()
            status, body = self._request(path)
        if not (200 <= status < 300):
            raise QbitError(f"info query failed (HTTP {status})")
        try:
            data = json.loads(body.decode("utf-8", errors="replace"))
        except Exception:
            return []
        return data if isinstance(data, list) else []

    def _call(self, path: str, form: dict | None = None) -> tuple[int, bytes]:
        """GET (form=None) or POST form, re-logging in once on 403."""
        self._ensure_login()
        kw = {"method": "POST", "form": form} if form is not None else {}
        status, body = self._request(path, **kw)
        if status == 403:
            self._logged_in = False
            self.login()
            status, body = self._request(path, **kw)
        if not (200 <= status < 300):
            raise QbitError(f"{path} failed (HTTP {status}): {body[:160].decode(errors='replace')}")
        return status, body

    def files(self, ih: str) -> list[dict]:
        _, body = self._call("/api/v2/torrents/files?" + urllib.parse.urlencode({"hash": ih}))
        try:
            data = json.loads(body.decode("utf-8", errors="replace"))
        except Exception:
            return []
        return data if isinstance(data, list) else []

    def delete(self, hashes: list[str], delete_files: bool = False) -> None:
        self._call("/api/v2/torrents/delete",
                   {"hashes": "|".join(hashes), "deleteFiles": "true" if delete_files else "false"})

    def add_trackers(self, ih: str, trackers: list[str]) -> None:
        if trackers:
            self._call("/api/v2/torrents/addTrackers", {"hash": ih, "urls": "\n".join(trackers)})

    def reannounce(self, hashes: list[str]) -> None:
        self._call("/api/v2/torrents/reannounce", {"hashes": "|".join(hashes)})

    def set_location(self, hashes: list[str], location: str) -> None:
        """Move torrents (and their files) to another folder."""
        self._call("/api/v2/torrents/setLocation", {"hashes": "|".join(hashes), "location": location})

    def downloads(self, *, category: str = "") -> list[dict]:
        """Return torrents list, optionally filtered by qBit category."""
        self._ensure_login()
        params = {"sort": "added_on", "reverse": "true"}
        if category:
            params["category"] = category
        path = "/api/v2/torrents/info?" + urllib.parse.urlencode(params)

        status, body = self._request(path)
        if status == 403:
            self._logged_in = False
            self.login()
            status, body = self._request(path)

        text = body.decode("utf-8", errors="replace")
        if not (200 <= status < 300):
            raise QbitError(f"downloads query failed (HTTP {status}): {text[:200]}")
        try:
            data = json.loads(text)
        except Exception as e:
            raise QbitError(f"downloads parse failed: {e}") from e
        if not isinstance(data, list):
            return []
        return data

    def maindata(self, rid: int = 0) -> dict:
        """/sync/maindata: with rid=0 every torrent, after that only what changed since that rid
        (a small reply, so polling it every few seconds is light on both ends)."""
        self._ensure_login()
        path = f"/api/v2/sync/maindata?rid={int(rid)}"
        status, body = self._request(path)
        if status == 403:
            self._logged_in = False
            self.login()
            status, body = self._request(path)
        text = body.decode("utf-8", errors="replace")
        if not (200 <= status < 300):
            raise QbitError(f"sync query failed (HTTP {status}): {text[:200]}")
        try:
            data = json.loads(text)
        except Exception as e:
            raise QbitError(f"sync parse failed: {e}") from e
        return data if isinstance(data, dict) else {}


def _build_multipart(fields: list[tuple[str, str]], boundary: str) -> bytes:
    """Build a simple multipart/form-data body from (name, value) tuples."""
    out = []
    for name, value in fields:
        out.append(f"--{boundary}\r\n".encode())
        if isinstance(value, tuple):            # (filename, bytes, content_type)
            fname, data, ctype = value
            out.append(f'Content-Disposition: form-data; name="{name}"; filename="{fname}"\r\n'
                       f"Content-Type: {ctype}\r\n\r\n".encode())
            out.append(data)
        else:
            out.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode())
            out.append(str(value).encode("utf-8"))
        out.append(b"\r\n")
    out.append(f"--{boundary}--\r\n".encode())
    return b"".join(out)


_qbit_client: QbitClient | None = None
_offsite_client: QbitClient | None = None


def _env_value(v: str) -> str:
    """One offsite.env value, read like offsite_sync.env_value: "quoted" (a # inside stays) or bare,
    and a "   # comment" after either is dropped."""
    v = v.strip()
    if len(v) >= 2 and v[0] in "\"'":
        end = v.find(v[0], 1)
        if end > 0 and re.match(r"\s+#", v[end + 1:]):
            return v[1:end]             # "value"   # comment
        if v[-1] == v[0]:
            return v[1:-1]              # the whole value quoted (a quote inside stays, as before)
    return "" if v.startswith("#") else re.split(r"\s+#", v, maxsplit=1)[0].strip()


def _offsite_settings() -> dict:
    """OFFSITE_QBIT_URL / _USER / _PASS from scripts/offsite/offsite.env ({} when missing, or when
    the offsite box is switched off in 🎛 Features)."""
    if not features.on("offsite"):
        return {}
    out = {}
    try:
        with open(OFFSITE_ENV, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line.startswith("OFFSITE_QBIT_") and "=" in line:
                    k, v = line.split("=", 1)
                    out[k.strip()] = _env_value(v)
    except OSError:
        return {}
    return out


def _offsite_login_set() -> bool:
    sb = _offsite_settings()
    return all(sb.get(k) for k in ("OFFSITE_QBIT_URL", "OFFSITE_QBIT_USER", "OFFSITE_QBIT_PASS"))


def offsite_only() -> bool:
    """True when the Pi has no qBittorrent of its own (QBIT_USER / QBIT_PASS not set) and the offsite box's
    login is set. Everything then happens on the offsite box: downloads go there whatever QBIT_OFFSITE
    says, and no screen, alert or background job mentions or calls a qBittorrent on the Pi."""
    return not qbit_is_configured() and _offsite_login_set()


def downloads_ready() -> bool:
    """True when there is a qBittorrent to send downloads to: the Pi's, or the offsite box's alone."""
    return qbit_is_configured() or offsite_only()


def offsite_adds_on() -> bool:
    """True when new downloads should go to the offsite box: QBIT_OFFSITE=on and its login is set, or the
    offsite box is the only qBittorrent there is (offsite_only)."""
    if not QBIT_OFFSITE and qbit_is_configured():
        return False
    return _offsite_login_set()


def _get_offsite_qbit() -> QbitClient:
    global _offsite_client
    if _offsite_client is None:
        sb = _offsite_settings()
        _offsite_client = QbitClient(sb.get("OFFSITE_QBIT_URL", ""), sb.get("OFFSITE_QBIT_USER", ""),
                                     sb.get("OFFSITE_QBIT_PASS", ""), timeout=QBIT_TIMEOUT)
    return _offsite_client


def _offsite_category(save_path: str | None) -> str:
    """The offsite box category for a Pi save path; the offsite box sync maps it back (OFFSITE_DEST)."""
    return {QBIT_MOVIES_PATH: "sb-movies", QBIT_SHOWS_PATH: "sb-shows",
            QBIT_AUDIOBOOKS_PATH: "sb-audiobooks"}.get(save_path or "", "sb-other")


def _get_qbit() -> QbitClient:
    global _qbit_client
    if _qbit_client is None:
        _qbit_client = QbitClient(QBIT_URL, QBIT_USER, QBIT_PASS, timeout=QBIT_TIMEOUT)
    return _qbit_client


def qbit_is_configured() -> bool:
    return bool(QBIT_URL and QBIT_USER and QBIT_PASS)


async def qbit_add_async(url: str, *, save_path: str | None = None, category: str | None = None) -> dict:
    def _do() -> dict:
        return _get_qbit().add(
            [url],
            category=QBIT_CATEGORY if category is None else category,
            save_path=(QBIT_SAVE_PATH if save_path is None else save_path),
            paused=QBIT_PAUSED,
        )
    return await asyncio.to_thread(_do)


# -------------------------------------------------------------
# Reliable add: fetch .torrent ourselves, upload it, then VERIFY
# -------------------------------------------------------------
# Why: (1) qBit 5.x answers "pending" for anything it still has to fetch,
# which isn't a confirmation; (2) Jackett's download links point at
# JACKETT_HOST (e.g. http://127.0.0.1:9117/dl/…), which the qBittorrent
# *container* can't reach — its 127.0.0.1 is itself. The bot runs on the
# host and *can* reach Jackett, so it downloads the .torrent and uploads
# the file. Afterwards we poll torrents/info by info-hash to confirm.
QBIT_VERIFY_SECONDS = int(_env("QBIT_VERIFY_SECONDS", "15"))
# 🏹 Hunt lists are only grabbed from while fresh: PrivIndex's freeleech can end at any time
HUNT_FRESH_SECONDS = int(_env("HUNT_FRESH_MIN", "30") or "30") * 60


# Public trackers appended to bare magnets (and pushed to torrents stuck on
# "fetching metadata"): a magnet with no/dead trackers relies on DHT alone,
# which is the #1 reason qBittorrent sits on metaDL forever.
# QBIT_EXTRA_TRACKERS="none" disables this.
_DEFAULT_TRACKERS = (
    "udp://tracker.opentrackr.org:1337/announce,"
    "udp://open.demonii.com:1337/announce,"
    "udp://open.stealth.si:80/announce,"
    "udp://tracker.torrent.eu.org:451/announce,"
    "udp://exodus.desync.com:6969/announce,"
    "udp://tracker.openbittorrent.com:6969/announce,"
    "https://tracker.tamersunion.org:443/announce"
)
_tr_env = _env("QBIT_EXTRA_TRACKERS", _DEFAULT_TRACKERS)
EXTRA_TRACKERS = [] if _tr_env.lower() in ("none", "off", "0", "false") else \
    [t.strip() for t in re.split(r"[,\s]+", _tr_env) if t.strip()]


def magnet_with_trackers(magnet: str) -> str:
    if not magnet.startswith("magnet:?") or not EXTRA_TRACKERS:
        return magnet
    have = {urllib.parse.unquote(v) for k, v in urllib.parse.parse_qsl(magnet[8:]) if k == "tr"}
    extra = [t for t in EXTRA_TRACKERS if t not in have]
    return magnet + "".join("&tr=" + urllib.parse.quote(t, safe="") for t in extra)


def magnet_infohash(magnet: str) -> str:
    """Lower-case hex v1 info-hash from a magnet (handles base32)."""
    h = _magnet_btih(magnet or "").split("&")[0].strip()
    if re.fullmatch(r"[0-9a-fA-F]{40}", h):
        return h.lower()
    if re.fullmatch(r"[A-Za-z2-7]{32}", h):
        try:
            return base64.b32decode(h.upper()).hex()
        except Exception:
            return ""
    return ""


def _bdecode_info_span(data: bytes) -> tuple[int, int] | None:
    """Return (start, end) byte span of the top-level 'info' value in a
    bencoded .torrent, or None. Minimal bencode walker."""
    def walk(i: int) -> int:
        c = data[i:i + 1]
        if c == b"i":
            return data.index(b"e", i) + 1
        if c in (b"l", b"d"):
            i += 1
            while data[i:i + 1] != b"e":
                i = walk(i)
            return i + 1
        colon = data.index(b":", i)
        return colon + 1 + int(data[i:colon])
    try:
        if data[:1] != b"d":
            return None
        i = 1
        while data[i:i + 1] != b"e":
            colon = data.index(b":", i)
            klen = int(data[i:colon])
            key = data[colon + 1:colon + 1 + klen]
            vstart = colon + 1 + klen
            vend = walk(vstart)
            if key == b"info":
                return vstart, vend
            i = vend
    except Exception:
        return None
    return None


def torrent_infohash(data: bytes) -> str:
    span = _bdecode_info_span(data)
    return hashlib.sha1(data[span[0]:span[1]]).hexdigest() if span else ""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):
        return None


def fetch_torrent_link(url: str, timeout: int = 30) -> tuple[bytes | None, str, str]:
    """Fetch a Jackett/.torrent link. Returns (torrent_bytes, magnet, error).
    Jackett often answers 301/302 → magnet: — we capture that instead of
    letting urllib choke on the magnet scheme."""
    opener = urllib.request.build_opener(_NoRedirect)
    for _ in range(5):
        req = urllib.request.Request(url, headers={"User-Agent": "DevOpsBot/2.0"})
        try:
            with opener.open(req, timeout=timeout) as resp:
                body = resp.read()
                if body[:1] == b"d" and b"4:info" in body[:4096] or _bdecode_info_span(body):
                    return body, "", ""
                return None, "", f"not a .torrent (HTTP {resp.status}, {len(body)} bytes)"
        except urllib.error.HTTPError as e:
            if e.code in (301, 302, 303, 307, 308):
                loc = e.headers.get("Location") or ""
                if loc.startswith("magnet:"):
                    return None, loc, ""
                if not loc:
                    return None, "", f"redirect without Location (HTTP {e.code})"
                url = urllib.parse.urljoin(url, loc)
                continue
            return None, "", f"HTTP {e.code}"
        except Exception as e:
            return None, "", f"{type(e).__name__}: {e}"
    return None, "", "too many redirects"


_QBIT_STATE_TEXT = {
    "metaDL": "fetching metadata from peers", "forcedMetaDL": "fetching metadata from peers",
    "downloading": "downloading", "forcedDL": "downloading (forced)",
    "stalledDL": "stalled — no peers yet", "queuedDL": "queued (qBit queue limit)",
    "pausedDL": "paused", "stoppedDL": "stopped", "checkingDL": "checking files",
    "checkingResumeData": "checking files", "allocating": "allocating disk space",
    "uploading": "already complete — seeding", "stalledUP": "already complete",
    "pausedUP": "already complete", "stoppedUP": "already complete",
    "error": "error", "missingFiles": "missing files", "moving": "moving files",
}


def _state_text(t: dict) -> str:
    return _QBIT_STATE_TEXT.get(t.get("state", ""), t.get("state", ""))


def _verify_in_qbit(ih: str, seconds: int, *, before: set | None = None,
                    category: str = "", name_hint: str = "",
                    client: QbitClient | None = None) -> dict | None:
    """Poll until the torrent shows up. Looks it up by info-hash first; if
    that never matches (v2/hybrid torrents, or no hash known) a torrent that
    newly appeared in the category since `before` counts too."""
    qb = client or _get_qbit()
    deadline = time.time() + seconds
    while True:
        rows = []
        if ih:
            try:
                rows = qb.info([ih])
            except Exception as e:
                print(f"[qbit] verify failed: {e}")
        if not rows and before is not None:
            try:
                new = [x for x in qb.downloads(category=category) if x.get("hash") not in before]
            except Exception:
                new = []
            if name_hint:
                # Only accept a torrent whose name shares words with the result
                # title, so a torrent added at the same moment by someone else
                # (watchlist poll, another chat) isn't mistaken for ours.
                hint = {w for w in _normalize_words(name_hint) if len(w) > 1}
                scored = [(len(hint & set(_normalize_words(x.get("name") or ""))), x) for x in new]
                scored = [sx for sx in scored if sx[0] > 0 or not hint]
                scored.sort(key=lambda sx: -sx[0])
                new = [x for _, x in scored]
            rows = new[:1]
        if rows:
            return rows[0]
        if time.time() >= deadline:
            return None
        time.sleep(1.5)


def qbit_add_verified(result: dict, *, save_path: str | None = None,
                      category: str | None = None, verify_seconds: int | None = None,
                      seed_only: bool | None = None) -> dict:
    """Blocking. Add a Jackett result as reliably as possible and confirm it.

    Returns {"ok": bool, "method": str, "hash": str, "torrent": dict|None,
             "state_text": str, "error": str, "duplicate": bool}."""
    res = _qbit_add_verified(result, save_path=save_path, category=category,
                             verify_seconds=verify_seconds, seed_only=seed_only)
    res["client"] = "offsite" if res.pop("_offsite", False) else "pi"
    return res


def _qbit_add_verified(result: dict, *, save_path: str | None, category: str | None,
                       verify_seconds: int | None, seed_only: bool | None = None) -> dict:
    """seed_only: True = offsite box only, in a seed-only category (never copied to the Pi);
    False = the usual copy home; None = Hunt results seed only, the rest copy."""
    cat = QBIT_CATEGORY if category is None else category
    path = QBIT_SAVE_PATH if save_path is None else save_path
    hunt = bool(result.get("offsite_category"))
    if seed_only is None:
        seed_only = hunt
    if hunt or seed_only:
        # 🏹 Hunt and seed-only grabs go to the offsite box. Never on the Pi (it can't seed behind CGNAT),
        # and Hunt never from a stale list: freeleech can end, and then the download counts.
        why = ""
        if not offsite_adds_on():
            why = ("Hunt grabs go to the offsite box only, and it's off (QBIT_OFFSITE)" if hunt
                   else "seed only needs the offsite box, and it's off (QBIT_OFFSITE)")
        elif hunt and time.time() - float(result.get("checked_at") or 0) > HUNT_FRESH_SECONDS:
            why = (f"this list is over {HUNT_FRESH_SECONDS // 60} min old and freeleech may have ended: "
                   "open 🏹 Hunt again")
        if why:
            return {"ok": False, "method": "", "hash": "", "torrent": None, "duplicate": False,
                    "state_text": "", "error": why}
    if offsite_adds_on():
        # The Pi fetches the .torrent (the offsite box can't reach Jackett) and uploads it there.
        if seed_only:
            cat = result.get("offsite_category") or DL_SEED_CATEGORY
        else:
            cat = _offsite_category(save_path)
        qb, path = _get_offsite_qbit(), ""
        out = _qbit_add_to(qb, result, cat, path, verify_seconds)
        out["_offsite"] = True
        return out
    return _qbit_add_to(_get_qbit(), result, cat, path, verify_seconds)


def seed_only_categories() -> set[str]:
    """The categories the offsite box sync never copies to the Pi: OFFSITE_SEED_ONLY in offsite.env (its
    default px-hunt,seed, read with the sync's own rules), plus DL_SEED_CATEGORY."""
    raw = "px-hunt,seed"
    try:
        with open(OFFSITE_ENV, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                k, sep, v = line.partition("=")
                if sep and k.strip() == "OFFSITE_SEED_ONLY":
                    raw = _env_value(v) or raw
    except OSError:
        pass
    cats = {c.strip().lower() for c in raw.split(",") if c.strip() and c.strip().lower() not in ("off", "none")}
    return cats | {DL_SEED_CATEGORY.lower()}


def _copy_instead_of_seed(qb, t: dict, cat: str, ih: str) -> tuple[dict, str]:
    """Already on the offsite box as seed only (🌱 Seed only or 🏹 Hunt) and now asked to 📥 copy it to the
    Pi: move it to the copy category, else the sync would never copy it. Returns (row, method)."""
    old = (t.get("category") or "").lower()
    seed = seed_only_categories()
    if not cat or old == cat.lower() or old not in seed or cat.lower() in seed:
        return t, "existing"
    try:
        qb._call("/api/v2/torrents/setCategory", {"hashes": t.get("hash") or ih, "category": cat})
    except Exception as e:  # noqa: BLE001 — the grab is still there, it just keeps seeding only
        print(f"[qbit] couldn't move {t.get('name')!r} from {old} to {cat}: {e}")
        return t, "existing"
    print(f"[qbit] {t.get('name')!r} was seed only ({old}): now {cat}, so the offsite box sync copies it")
    return dict(t, category=cat), "existing, now copies to the Pi"


def _qbit_add_to(qb: "QbitClient", result: dict, cat: str, path: str,
                 verify_seconds: int | None) -> dict:
    magnet = result.get("magnet") or ""
    link = result.get("link") or ""
    if not magnet and str(result.get("url") or "").startswith("magnet:"):
        magnet = result["url"]
    if not link and str(result.get("url") or "").startswith("http"):
        link = result["url"]
    verify_seconds = QBIT_VERIFY_SECONDS if verify_seconds is None else verify_seconds
    title = result.get("title") or ""
    rtag = ratio_tag(result)
    tags = (rtag,) if rtag else ()

    tfile, ih, notes = None, magnet_infohash(magnet), []
    if link:
        tfile, redirect_magnet, err = fetch_torrent_link(link)
        if tfile:
            ih = torrent_infohash(tfile) or ih
        elif redirect_magnet:
            magnet = magnet or redirect_magnet
            ih = ih or magnet_infohash(redirect_magnet)
        elif err:
            notes.append(f".torrent fetch: {err}")

    # Already in qBit? (qBit silently ignores duplicates)
    if ih:
        try:
            existing = qb.info([ih])
        except Exception:
            existing = []
        if existing:
            t = existing[0]
            t, method = _copy_instead_of_seed(qb, t, cat, ih)
            return {"ok": True, "method": method, "hash": t.get("hash") or ih, "torrent": t,
                    "duplicate": True, "state_text": _state_text(t), "error": ""}

    try:
        before = {x.get("hash") for x in qb.downloads(category=cat)}
    except Exception:
        before = None

    def _ok(t, method):
        return {"ok": True, "method": method, "hash": t.get("hash") or ih, "torrent": t,
                "duplicate": False, "state_text": _state_text(t), "error": ""}

    add: dict = {}
    method = ""
    if tfile:
        method = "torrent file"
        try:
            add = qb.add([], category=cat, save_path=path, paused=QBIT_PAUSED, torrent_file=tfile, tags=tags)
            t = _verify_in_qbit(ih, verify_seconds, before=before, category=cat, name_hint=title,
                                client=qb)
            if t:
                return _ok(t, method)
            notes.append("qBittorrent didn't show the uploaded .torrent")
        except QbitError as e:
            msg = str(e)
            if "unreachable" in msg or "login failed" in msg or "not configured" in msg:
                # qBit itself is down / credentials wrong — retrying via magnet won't help.
                return {"ok": False, "method": method, "hash": ih, "torrent": None, "duplicate": False,
                        "state_text": "", "error": f"qBittorrent problem: {msg[:200]}"}
            notes.append(f".torrent rejected by qBittorrent: {msg}")
        print(f"[qbit] .torrent upload not confirmed ({notes[-1]}); "
              + ("trying magnet" if magnet else "no magnet to fall back to"))
        if not magnet:
            return {"ok": False, "method": method, "hash": ih, "torrent": None, "duplicate": False,
                    "state_text": "", "error": "; ".join(notes)}
    if magnet:
        method = "magnet" if not method else method + " → magnet"
        private = bool(result.get("private")) or (tfile is not None and b"7:privatei1e" in tfile)
        add = qb.add([magnet if private else magnet_with_trackers(magnet)],
                     category=cat, save_path=path, paused=QBIT_PAUSED, tags=tags)
        mih = magnet_infohash(magnet) or ih
    elif link:
        # Last resort: let qBit fetch the link itself (only works if qBit can reach it).
        method = "link (fetched by qBit)"
        add = qb.add([link], category=cat, save_path=path, paused=QBIT_PAUSED, tags=tags)
        mih = ih
    else:
        return {"ok": False, "method": "", "hash": "", "torrent": None, "duplicate": False,
                "state_text": "", "error": "result has no magnet or download link"}

    t = _verify_in_qbit(mih, verify_seconds, before=before, category=cat, name_hint=title,
                        client=qb)
    if t:
        return _ok(t, method)
    ih = mih
    if before is None and not ih and add.get("state") == "added":
        return {"ok": True, "method": method, "hash": "", "torrent": None, "duplicate": False,
                "state_text": "accepted by qBittorrent", "error": ""}
    why = "; ".join(notes)
    if method.startswith("link"):
        why = (why + "; " if why else "") + (
            "qBittorrent had to fetch the link itself — if it runs in Docker it can't reach "
            f"{JACKETT_HOST} (that's its own localhost)")
    return {"ok": False, "method": method, "hash": ih, "torrent": None, "duplicate": False,
            "state_text": "", "error": f"not visible in qBittorrent after {verify_seconds}s"
            + (f" ({why})" if why else "") + f" · qBit replied: {add.get('raw', '')[:120]}"}


# One add at a time: verification diffs the category before/after, so two
# adds running at once (watchlist poll + /dl) could confuse each other.
import threading as _threading
_ADD_LOCK = _threading.Lock()


def _add_serialized(result: dict, **kw) -> dict:
    with _ADD_LOCK:
        return qbit_add_verified(result, **kw)


async def qbit_add_verified_async(result: dict, **kw) -> dict:
    return await asyncio.to_thread(_add_serialized, result, **kw)


async def qbit_version_async() -> str:
    return await asyncio.to_thread(lambda: _get_qbit().version())


def qbit_downloads(category: str | None = None) -> list[dict]:
    """Synchronous helper for gsbot2 formatter usage. Offsite box only: the offsite box's torrents."""
    effective_category = QBIT_CATEGORY if category is None else category
    if offsite_only():
        return [t for t in offsite_downloads()
                if not effective_category or (t.get("category") or "") == effective_category]
    return _get_qbit().downloads(category=effective_category)


# --- The offsite box in ⬇️ Downloads ------------------------------------------------------------------
# ⬇️ Downloads also lists the offsite box's torrents (Sonarr/Radarr grabs, /dl with QBIT_OFFSITE=on), each
# marked "_where": "offsite". Pause, resume, force start, recheck, reannounce and delete go to the
# offsite box's qBittorrent (RoutedQbit); moving them doesn't (the offsite box's category decides where the
# sync puts them). DOWNLOADS_OFFSITE=off hides them.
DOWNLOADS_OFFSITE = _env("DOWNLOADS_OFFSITE", "on").lower() not in ("0", "off", "false", "no")
# How often the offsite box's list is refreshed. Each refresh asks only for what changed since the last
# one (/sync/maindata), in the background: the live view never waits on the offsite box.
OFFSITE_LIST_TTL = max(3, int(_env("DOWNLOADS_OFFSITE_TTL", "5") or "5"))
# The first time (nothing listed yet), wait this long for the offsite box before showing the Pi alone.
OFFSITE_FIRST_WAIT = float(_env("DOWNLOADS_OFFSITE_FIRST_WAIT", "4") or "4")
OFFSITE_NO_MOVE = ("that one is on the offsite box: its category decides where the offsite box sync puts it "
                   "on the Pi, so the bot doesn't move it.")
_offsite_list: dict = {"ts": 0.0, "items": [], "error": ""}
_offsite_hashes: set[str] = set()
_offsite_list_lock = _threading.Lock()      # guards _offsite_list / _offsite_hashes
_offsite_refresh_lock = _threading.Lock()   # one request to the offsite box at a time, shared by every screen
_offsite_sync: dict = {"rid": 0, "torrents": {}}   # /sync/maindata state: hash → full torrent row
OFFSITE_OFFLINE_NOTE = "⚠️ The offsite box can't be reached right now: this is what the bot last saw."
# Where the offsite box sync (scripts/offsite/offsite_sync.py) records what it copied to the Pi.
OFFSITE_SYNC_STATE = _env("OFFSITE_SYNC_STATE", "") or os.path.join(
    os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "offsite-sync", "state.json")
_sync_state: dict = {"mtime": None, "synced": {}}


def offsite_listing_on() -> bool:
    """DOWNLOADS_OFFSITE=off hides the offsite box's torrents, unless they are all there is (offsite_only)."""
    return (DOWNLOADS_OFFSITE or not qbit_is_configured()) and _offsite_login_set()


def _synced() -> dict:
    """hash → {name, path, size, …} from the offsite box sync's state file; re-read only when it changes."""
    try:
        mtime = os.path.getmtime(OFFSITE_SYNC_STATE)
    except OSError:
        return {}
    if mtime != _sync_state["mtime"]:
        try:
            with open(OFFSITE_SYNC_STATE, encoding="utf-8") as fh:
                synced = json.load(fh).get("synced") or {}
        except (OSError, ValueError, AttributeError):
            synced = {}
        _sync_state.update(mtime=mtime, synced={k.lower(): v for k, v in synced.items() if isinstance(v, dict)})
    return _sync_state["synced"]


def offsite_local_path(ih: str) -> str:
    """Where the offsite box sync put this torrent's copy on the Pi, if it's still there; else ""."""
    path = (_synced().get((ih or "").lower()) or {}).get("path") or ""
    return path if path and os.path.exists(path) else ""


def _mark_offsite(t: dict, offline: bool = False) -> dict:
    t = dict(t, _where="offsite")
    local = offsite_local_path(t.get("hash") or "")
    if local:
        t["_local_path"] = local
    if offline:
        t["_sb_offline"] = True
    return t


def _offsite_poll() -> list[dict]:
    """Blocking, one request. The offsite box's torrents, from /sync/maindata: the first call (or after an
    error) gets them all, later calls only what changed, merged into the list kept here."""
    data = _get_offsite_qbit().maindata(_offsite_sync["rid"])
    torrents = _offsite_sync["torrents"]
    if data.get("full_update"):
        torrents = {}
    for h, row in (data.get("torrents") or {}).items():
        if isinstance(row, dict):
            torrents[h] = {**torrents.get(h, {}), **row, "hash": h}
    for h in data.get("torrents_removed") or []:
        torrents.pop(h, None)
    _offsite_sync.update(rid=int(data.get("rid") or 0), torrents=torrents)
    return sorted(torrents.values(), key=lambda t: int(t.get("added_on") or 0), reverse=True)


def _offsite_refresh() -> None:
    """Blocking. Refresh the cached offsite box list (the caller holds _offsite_refresh_lock)."""
    try:
        items = [_mark_offsite(t) for t in _offsite_poll()]
        err = ""
    except Exception as e:  # offsite box down must never break ⬇️ Downloads
        err = str(e)[:160]
        print(f"[downloads] offsite box list failed: {err}")
        _offsite_sync.update(rid=0, torrents={})   # start over with a full list next time
        with _offsite_list_lock:
            items = [_mark_offsite(t, offline=True) for t in _offsite_list["items"]]
    with _offsite_list_lock:
        _offsite_list.update(ts=time.time(), items=items, error=err)
        _offsite_hashes.clear()
        _offsite_hashes.update((t.get("hash") or "").lower() for t in items)


def _offsite_refresh_in_background() -> None:
    try:
        _offsite_refresh()
    finally:
        _offsite_refresh_lock.release()


def _offsite_changed(gone=()) -> None:
    """After the bot changed something on the offsite box: drop deleted torrents from the shown list now,
    and have the next look refresh it (in the background, like any other refresh). The /sync/maindata
    state (_offsite_sync) belongs to the refresh alone: the offsite box reports the removal there itself."""
    gone = {h.lower() for h in gone}
    with _offsite_list_lock:
        if gone:
            _offsite_list["items"] = [t for t in _offsite_list["items"]
                                      if (t.get("hash") or "").lower() not in gone]
        if _offsite_list["ts"]:
            _offsite_list["ts"] = min(_offsite_list["ts"], time.time() - OFFSITE_LIST_TTL)


def offsite_downloads() -> list[dict]:
    """The offsite box's torrents as last fetched. When that's older than OFFSITE_LIST_TTL a refresh starts
    in the background, so callers (the live view) never wait on the offsite box. Only the very first
    call waits, up to OFFSITE_FIRST_WAIT s. While the offsite box can't be reached: the last list it gave,
    marked "_sb_offline" ([] if it never answered since the bot started)."""
    with _offsite_list_lock:
        stale = time.time() - _offsite_list["ts"] >= OFFSITE_LIST_TTL
        never = _offsite_list["ts"] == 0.0
    if stale and _offsite_refresh_lock.acquire(blocking=False):
        th = _threading.Thread(target=_offsite_refresh_in_background, daemon=True, name="offsite-list")
        th.start()
        if never:   # nothing to show yet: give the offsite box a moment
            th.join(OFFSITE_FIRST_WAIT)
    elif never and _offsite_refresh_lock.acquire(timeout=OFFSITE_FIRST_WAIT):
        _offsite_refresh_lock.release()   # another screen fetched it meanwhile
    with _offsite_list_lock:
        return [dict(t) for t in _offsite_list["items"]]


def _offsite_fallback_row(ih: str) -> dict | None:
    """What the bot knows about an offsite box torrent while the offsite box is down: the last list it gave,
    else the offsite box sync's record of the copy on the Pi."""
    for t in _offsite_list["items"]:
        if (t.get("hash") or "").lower() == ih.lower():
            return _mark_offsite(t, offline=True)
    rec = _synced().get(ih.lower())
    local = offsite_local_path(ih)
    if not rec or not local:
        return None
    size = int(rec.get("size") or 0)
    return {"hash": ih, "name": rec.get("name") or os.path.basename(local), "size": size,
            "completed": size, "progress": 1.0, "state": "", "category": rec.get("category") or "",
            "_where": "offsite", "_local_path": local, "_sb_offline": True}


def _local_files(path: str, limit: int = 2000) -> list[dict]:
    """qBittorrent-style file rows for a copy on the Pi (names start with its own folder, like qBit's)."""
    base = os.path.dirname(path.rstrip("/"))
    if os.path.isfile(path):
        return [{"index": 0, "name": os.path.basename(path), "size": os.path.getsize(path),
                 "progress": 1.0, "priority": 1}]
    out: list[dict] = []
    for root, dirs, files in os.walk(path):
        dirs[:] = sorted(d for d in dirs if d != ".rsync-partial")
        for f in sorted(files):
            full = os.path.join(root, f)
            try:
                size = os.path.getsize(full)
            except OSError:
                continue
            out.append({"index": len(out), "name": os.path.relpath(full, base), "size": size,
                        "progress": 1.0, "priority": 1})
            if len(out) >= limit:
                return out
    return out


# Once everything downloads on the offsite box, the Pi's qBittorrent may be stopped on purpose. ⬇️ Downloads
# then shows the offsite box alone, with this note, instead of failing on the Pi's qBittorrent.
PI_QBIT_DOWN_NOTE = "The Pi's qBittorrent isn't answering, so this is the offsite box only."
_pi_list: dict = {"error": ""}


PI_QBIT_PARKED_NOTE = "The Pi's qBittorrent is off, so this is the offsite box only. Start it in /schedule."


def pi_qbit_parked() -> bool:
    """True while the Pi's qBittorrent is off on purpose (/schedule, `qbittorrent=manual`, not started).
    The background jobs that only look at it (library sort, the stalled-download watch, the rename
    check) skip their round then: nothing can have changed, and each try was a failed call and a log line
    (about 80 a day, 2026-12-23)."""
    try:
        import scheduler
        return scheduler.parked(os.environ.get("QBIT_CONTAINER", "").strip() or "qbittorrent")
    except Exception:  # noqa: BLE001
        return False


def pi_qbit_note() -> str:
    """The note under ⬇️ Downloads when the Pi's qBittorrent didn't answer: off on purpose or not."""
    return PI_QBIT_PARKED_NOTE if pi_qbit_parked() else PI_QBIT_DOWN_NOTE


def pi_qbit_down() -> bool:
    """True when the last ⬇️ Downloads read showed the offsite box alone because the Pi's qBittorrent failed."""
    return bool(_pi_list["error"]) and not offsite_only()


def qbit_downloads_all() -> list[dict]:
    """Blocking. Every torrent in the Pi's qBittorrent, plus the offsite box's when that's set up.
    With the offsite box set up, a Pi qBittorrent that's stopped or unreachable leaves the offsite box's list."""
    if offsite_only():      # no qBittorrent on the Pi: never asked, and no note about it
        _pi_list["error"] = ""
        sb = offsite_downloads()
        if not sb and _offsite_list["error"]:
            raise QbitError(f"the offsite box can't be reached right now ({_offsite_list['error']})")
        return sb
    sb_on = offsite_listing_on()
    try:
        items = qbit_downloads(category="")
        _pi_list["error"] = ""
    except Exception as e:
        if not sb_on:
            raise
        sb = offsite_downloads()
        if not sb and _offsite_list["error"]:
            raise                       # neither answers: show the Pi's error as before
        _pi_list["error"] = str(e)[:160]
        print(f"[downloads] Pi qBittorrent list failed, showing the offsite box only: {_pi_list['error']}")
        return sb
    if sb_on:
        here = {(t.get("hash") or "").lower() for t in items}
        items += [t for t in offsite_downloads() if (t.get("hash") or "").lower() not in here]
    return items


def on_offsite(ih: str) -> bool:
    """Offsite box only: every torrent is the offsite box's, also one the list hasn't caught up with yet."""
    return (ih or "").lower() in _offsite_hashes or offsite_only()


class RoutedQbit:
    """The Pi's qBittorrent, except for torrents listed from the offsite box: those go to the offsite box's
    qBittorrent (details, files, pause/resume, delete…). Moving one is refused (QbitError)."""

    def __init__(self, pi: "QbitClient"):
        self.pi = pi

    @staticmethod
    def _split(hashes) -> tuple[list[str], list[str]]:
        hashes = [h for h in hashes if h]
        return [h for h in hashes if not on_offsite(h)], [h for h in hashes if on_offsite(h)]

    def info(self, hashes: list[str]) -> list[dict]:
        pi, sb = self._split(hashes)
        rows = self.pi.info(pi) if pi else []
        if sb:
            try:
                rows += [_mark_offsite(t) for t in _get_offsite_qbit().info(sb)]
            except Exception as e:   # offsite box down: what the bot last saw, and the copy on the Pi
                print(f"[downloads] offsite box info failed: {str(e)[:160]}")
                rows += [r for r in (_offsite_fallback_row(h) for h in sb) if r]
        return rows

    def files(self, ih: str) -> list[dict]:
        if not on_offsite(ih):
            return self.pi.files(ih)
        try:
            return _get_offsite_qbit().files(ih)
        except Exception as e:   # offsite box down: list the copy on the Pi, if the sync made one
            local = offsite_local_path(ih)
            if local:
                return _local_files(local)
            raise QbitError("the offsite box can't be reached right now, and no copy of this one is on "
                            "the Pi yet") from e

    def delete(self, hashes: list[str], delete_files: bool = False) -> None:
        """On the offsite box, delete_files removes the offsite box's files only: the sync's copy on the Pi
        stays in the library."""
        pi, sb = self._split(hashes)
        if sb:
            _get_offsite_qbit().delete(sb, delete_files)
            _offsite_changed(gone=sb)
        if pi:
            self.pi.delete(pi, delete_files)

    def set_location(self, hashes: list[str], location: str) -> None:
        if any(on_offsite(h) for h in hashes):
            raise QbitError(OFFSITE_NO_MOVE)
        self.pi.set_location(hashes, location)

    def _call(self, path: str, form: dict | None = None):
        """Torrent actions (a form with hashes / hash) go to whichever qBittorrent has each torrent;
        everything else (speed limits, preferences, …) is the Pi's."""
        key = "hashes" if (form or {}).get("hashes") else "hash" if (form or {}).get("hash") else ""
        if not key:
            return self.pi._call(path, form)
        if path.endswith("/setLocation") and any(on_offsite(h) for h in form[key].split("|")):
            raise QbitError(OFFSITE_NO_MOVE)
        pi, sb = self._split(form[key].split("|"))
        res = None
        if sb:
            res = _get_offsite_qbit()._call(path, dict(form, **{key: "|".join(sb)}))
            _offsite_changed()
        if pi:
            res = self.pi._call(path, dict(form, **{key: "|".join(pi)}))
        return res

    def __getattr__(self, name):   # anything else (version, downloads, …) is the Pi's
        return getattr(self.pi, name)


def qbit_routed() -> RoutedQbit:
    """Offsite box only: the offsite box's qBittorrent takes every call, also those without a torrent."""
    return RoutedQbit(_get_offsite_qbit() if offsite_only() else _get_qbit())


def is_privindex(t: dict) -> bool:
    """A qBittorrent torrent from PrivIndex: its tracker, or a px-* category on the offsite box."""
    tr = ((t.get("tracker") or "") + " " + (t.get("magnet_uri") or "")).lower()
    if "privindex" in tr or "privindex-cdn" in tr:
        return True
    return (t.get("category") or "").lower().startswith("px-")


# =============================================================
# 🎨 FORMATTERS
# =============================================================
def _human_size(n: int) -> str:
    try:
        n = float(n)
    except Exception:
        return "?"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} PB"


def format_result(idx: int, r: dict, pick_link: str = "", selected: bool = False,
                  sent: bool = False, profile: dict | None = None) -> str:
    """One result line. When `pick_link` is given (a t.me deep link), the
    tracker name becomes a tappable link that toggles this result in the
    selection list — no scrolling down to numbered buttons."""
    name  = r.get("title") or "Unknown"
    seeds = r.get("seeders", 0)
    peers = r.get("peers", 0)
    size  = _human_size(r.get("size", 0))
    tracker = r.get("tracker") or ""
    if r.get("private") and tracker:
        tracker = "🔐 " + tracker

    src = "✅" if selected else ("📤" if sent else ("🧲" if r.get("magnet") else "🔗"))
    badge = " · ".join(b for b in (source_badge(r), freeleech_badge(r)) if b)
    if pick_link:
        tracker_part = f'  ·  {"✅" if selected else "👉"} <a href="{html.escape(pick_link, quote=True)}">' \
                       f'{html.escape(tracker or "pick")}</a>'
    else:
        tracker_part = f"  ·  <i>{html.escape(tracker)}</i>" if tracker else ""
    info = r.get("_av") or mp.parse(name)
    r["_av"] = info
    age = _age(float(r.get("published") or 0))
    if age:
        tracker_part += f"  ·  🕒 {age}"
    tags = mp.badges(info)
    extra = ""
    if tags:
        extra += f"\n   <i>{html.escape(tags, quote=False)}</i>"
    if profile is not None:
        extra += "\n   " + mp.fit_line(r, profile)
    return (
        f"<b>{idx}.</b> {src} " + (badge + " · " if badge else "") + f"<b>{html.escape(name[:90])}</b>\n"
        f"   🌱 <b>{seeds}</b>  📥 {peers}  💾 {size}"
        + tracker_part + extra
    )


PICK_DEEPLINK_PREFIX = "dlp_"   # /start dlp_<tag>_<idx>


def is_px_result(r: dict) -> bool:
    """A /dl search result from PrivIndex."""
    return (r.get("tracker_id") or "").lower() == "privindex" or source_name(r) == "PrivIndex"


def is_freeleech(r: dict) -> bool:
    """A private-indexer result whose download doesn't count against your ratio
    (Jackett's DownloadVolumeFactor is 0). Public trackers are left out: Jackett
    gives many of them a factor of 0 too, which means nothing there."""
    return r.get("dl_factor") == 0 and (bool(r.get("private")) or is_px_result(r))


# qBittorrent tag a private-indexer grab gets: how much of its download the tracker counts, as Jackett
# said when it was grabbed (freeleech can end later). 📊 /ratio leaves freeleech out of the offsite box's
# downloaded total by these tags.
RATIO_TAGS = {0.0: "freeleech", 0.5: "halfleech", 1.0: "not-freeleech"}


def ratio_tag(r: dict) -> str:
    """"freeleech" / "halfleech" / "not-freeleech" for a private-indexer result, "" otherwise."""
    if not (r.get("private") or is_px_result(r)):
        return ""
    f = r.get("dl_factor")
    if f is None:
        return ""
    try:
        f = float(f)
    except (TypeError, ValueError):
        return ""
    return RATIO_TAGS.get(min(f, 1.0), "")


def freeleech_badge(r: dict) -> str:
    if not is_freeleech(r):
        return ""
    up = r.get("ul_factor")
    return "🆓" + (f" ⬆️ {up:g}x" if up and up > 1 else "")


def public_count(results: list[dict]) -> int:
    """How many results come from public trackers (no 🔐)."""
    return sum(1 for r in results if not r.get("private"))


def private_counts(results: list[dict]) -> list[tuple[str, int]]:
    """[("PrivIndex", 3), …]: how many results come from each private indexer."""
    counts: dict[str, int] = {}
    for r in results:
        name = source_name(r)
        if name:
            counts[name] = counts.get(name, 0) + 1
    return sorted(counts.items(), key=lambda kv: -kv[1])


def _pick_link(bot_username: str, tag: str, idx: int) -> str:
    if not bot_username:
        return ""
    return f"https://t.me/{bot_username}?start={PICK_DEEPLINK_PREFIX}{tag}_{idx}"


# =============================================================
# 🧩 QUERY PARSING — season/episode + year extraction (no LLM needed)
# =============================================================
# Matches "season 13 episode 23", "s13e23", "s13 e23", "season13episode23", …
_SEASON_EPISODE_RE = re.compile(
    r"\bs(?:eason)?\.?\s*(\d{1,3})\s*e(?:pisode|p)?\.?\s*(\d{1,4})\b",
    re.IGNORECASE,
)
# Matches a standalone "season 13" / "s13" with no episode number.
_SEASON_ONLY_RE = re.compile(r"\bs(?:eason)?\.?\s*(\d{1,3})\b", re.IGNORECASE)
# A 4-digit year, 1900-2099, used both to build a tighter query and to
# disambiguate identically-named releases from different years.
_YEAR_RE = re.compile(r"\b(19\d{2}|20\d{2})\b")
_QUALITY_RE = re.compile(r"\b(2160p|4k|1080p|720p|480p)\b", re.IGNORECASE)

QUALITY_ORDER = {
    "any": 0,
    "480p": 1,
    "720p": 2,
    "1080p": 3,
    "2160p": 4,
    "4k": 4,
}

MEDIA_TYPES = {"movie", "show"}


def parse_dl_query(raw_query: str) -> dict:
    """Extract season/episode/year hints from the user's free-text /dl query
    so we can (a) build a tighter Jackett search query and (b) match results
    against the actual SxxEyy pattern real torrent titles use, instead of
    literally requiring the words "season"/"episode" to appear in the title
    (which they basically never do — that's why "Love Island Season 13
    Episode 23" was matching nothing: real releases are titled things like
    "Love.Island.S13E23.1080p.WEB.h264").

    Returns a dict: {"title": str, "season": int|None, "episode": int|None,
    "year": int|None, "search_query": str} — search_query is what actually
    gets sent to Jackett (title + SxxEyy compacted, since that's the format
    indexers actually index on)."""
    q = (raw_query or "").strip()

    season = episode = year = None
    quality = None

    m = _SEASON_EPISODE_RE.search(q)
    if m:
        season, episode = int(m.group(1)), int(m.group(2))
        q = q[:m.start()] + q[m.end():]
    else:
        m = _SEASON_ONLY_RE.search(q)
        if m:
            season = int(m.group(1))
            q = q[:m.start()] + q[m.end():]

    qm = _QUALITY_RE.search(q)
    if qm:
        quality_raw = qm.group(1).lower()
        quality = "2160p" if quality_raw == "4k" else quality_raw
        q = q[:qm.start()] + q[qm.end():]

    ym = _YEAR_RE.search(q)
    if ym:
        year = int(ym.group(1))
        # Only strip the year out of the title text itself if it's not
        # plausibly part of the show name (rare, but avoids mangling
        # something like "2012" or "1984"-style titles). Simple heuristic:
        # strip it if there's other non-year text left in the query.
        remaining_without_year = (q[:ym.start()] + q[ym.end():]).strip()
        if _normalize_words(remaining_without_year):
            q = q[:ym.start()] + q[ym.end():]

    title = re.sub(r"\s+", " ", q).strip()

    search_query = title
    if season is not None and episode is not None:
        search_query = f"{title} S{season:02d}E{episode:02d}"
    elif season is not None:
        search_query = f"{title} S{season:02d}"
    elif year is not None:
        search_query = f"{title} {year}"

    media_type = "show" if season is not None else None

    return {
        "title": title,
        "season": season,
        "episode": episode,
        "year": year,
        "quality": quality,
        "media_type": media_type,
        "search_query": search_query,
    }


def _matches_season_episode_raw(raw_title: str, season: int | None,
                                 episode: int | None) -> bool:
    if season is None:
        return True
    raw = raw_title or ""
    if episode is not None:
        pattern = re.compile(
            rf"\bs0*{season}e0*{episode}\b", re.IGNORECASE
        )
        return bool(pattern.search(raw))
    # NOTE: deliberately no trailing \b here — "S13E05" has no word
    # boundary between the "3" and the "E" (both are \w chars), so a
    # trailing \b would fail to match season-only against titles that
    # actually do carry an episode tag. (?!\d) alone is enough to reject
    # a longer season number sharing the same prefix (e.g. "S130" vs "S13").
    pattern = re.compile(rf"\bs0*{season}(?!\d)", re.IGNORECASE)
    return bool(pattern.search(raw))


_EPISODE_RANGE_RE = re.compile(r"e\d{1,3}\s*[-~]\s*e?\d{1,3}", re.IGNORECASE)
_SEASON_RANGE_RE = re.compile(
    r"\b(?:s|seasons?[\s._-]*)0*(\d{1,2})\s*[-~–]\s*(?:s|seasons?[\s._-]*)?0*(\d{1,2})(?!\d)",
    re.IGNORECASE,
)
_ANY_SEASON_TAG_RE = re.compile(r"\b(?:s\d{1,2}|season[\s._-]*\d{1,2})(?!\d)", re.IGNORECASE)


def season_pack_kind(raw_title: str, season: int) -> int:
    """Classify a torrent title as a pack for `season`.

    Returns 3 = exact single-season pack ("S03", "Season 3"),
            2 = multi-season range covering it ("S01-S03", "Seasons 1-4"),
            1 = complete-series pack with no season numbers at all,
            0 = not a pack for that season (e.g. a single episode S03E05).
    """
    raw = raw_title or ""
    single_ep = re.search(rf"\bs0*{season}\s*e\d", raw, re.IGNORECASE) or \
        re.search(rf"\b0*{season}x\d{{2}}\b", raw, re.IGNORECASE)
    if single_ep:
        # "S03E01-E12" style = whole season in one torrent; anything else
        # with an episode tag is a single episode.
        return 3 if _EPISODE_RANGE_RE.search(raw) else 0
    for m in _SEASON_RANGE_RE.finditer(raw):
        a, b = int(m.group(1)), int(m.group(2))
        if a < b and a <= season <= b:
            return 2
    if re.search(rf"\bs0*{season}(?!\d)(?!\s*e\d)", raw, re.IGNORECASE):
        return 3
    if re.search(rf"\bseason[\s._-]*0*{season}(?!\d)", raw, re.IGNORECASE):
        return 3
    if re.search(r"\bcomplete\b", raw, re.IGNORECASE) and not _ANY_SEASON_TAG_RE.search(raw) \
            and not re.search(r"\bs\d{1,2}e\d", raw, re.IGNORECASE):
        return 1
    return 0


# =============================================================
# 🎯 SCORING / FILTERING
# =============================================================
def _normalize_words(s: str) -> list[str]:
    return re.findall(r"\w+", (s or "").lower())


def _quality_rank_from_title(raw_title: str) -> int:
    low = (raw_title or "").lower()
    if "2160p" in low or "4k" in low:
        return QUALITY_ORDER["2160p"]
    if "1080p" in low:
        return QUALITY_ORDER["1080p"]
    if "720p" in low:
        return QUALITY_ORDER["720p"]
    if "480p" in low:
        return QUALITY_ORDER["480p"]
    return QUALITY_ORDER["any"]


def _filter_and_sort(results: list[dict], parsed: dict, min_seeders: int | None = None) -> list[dict]:
    title = (parsed.get("title") or "").lower()
    title_words = _normalize_words(title)
    season = parsed.get("season")
    episode = parsed.get("episode")
    requested_quality = (parsed.get("quality") or "any").lower()
    season_pack = bool(parsed.get("season_pack"))

    def is_relevant(r: dict) -> bool:
        raw_title = r.get("title", "")
        words = _normalize_words(raw_title)
        if title_words and not all(w in words for w in title_words):
            return False
        # Skip low-health torrents (default hides zero-seed entries).
        if int(r.get("seeders", 0) or 0) < (DL_MIN_SEEDERS if min_seeders is None else min_seeders):
            return False
        # If the user asked for a specific season/episode, only keep results
        # that actually carry that SxxEyy tag — otherwise a search for
        # "Love Island S13E23" would still show every Love Island episode
        # ever indexed (all of which contain the words "love" and "island").
        if season_pack and season is not None:
            if not season_pack_kind(raw_title, season):
                return False
        elif not _matches_season_episode_raw(raw_title, season, episode):
            return False

        joined = " ".join(words)
        deny_words = DL_BLOCK_WORDS + DL_ADULT_BLOCK_WORDS
        if deny_words and any(b in joined for b in deny_words):
            return False

        if requested_quality in QUALITY_ORDER and requested_quality != "any":
            wanted_rank = QUALITY_ORDER[requested_quality]
            got_rank = _quality_rank_from_title(raw_title)
            if got_rank < wanted_rank:
                return False
        return True

    filtered = [r for r in results if is_relevant(r)]
    if not filtered:
        # NOTE: we deliberately do NOT fall back to "just show everything"
        # here anymore. If literally nothing matches the search title, an
        # indexer almost certainly ignored the query (e.g. returned its
        # generic/trending feed) rather than the user's search genuinely
        # having zero matching titles among a whole page of results — and
        # showing 8 unrelated torrents as if they were "results for X" is
        # worse than an honest "no results found".
        return []

    # Primary sort: seeders desc. Secondary: quality + title match.
    def score(r: dict) -> tuple:
        name = (r.get("title") or "").lower()
        quality = _quality_rank_from_title(name)
        title_match = 1 if (title_words and all(w in _normalize_words(name) for w in title_words)) else 0
        # Season packs: exact single-season packs first, then ranges, then
        # complete-series packs — each group sorted by seeders.
        pack = season_pack_kind(name, season) if (season_pack and season is not None) else 0
        return (pack, r.get("seeders", 0), title_match, quality, r.get("size", 0))

    filtered.sort(key=score, reverse=True)
    return filtered


def _detect_year_groups(results: list[dict]) -> dict[int, int]:
    """Count how many results mention each distinct year in their title.
    Used to detect ambiguous searches like "borat" which could mean the
    2006 or 2020 movie — if results cluster into 2+ years with meaningful
    representation, we ask the user to disambiguate instead of just
    dumping whichever year happens to have more seeders."""
    counts: dict[int, int] = {}
    for r in results:
        title = r.get("title") or ""
        for ym in _YEAR_RE.finditer(title):
            y = int(ym.group(1))
            counts[y] = counts.get(y, 0) + 1
    return counts


def _needs_disambiguation(results: list[dict], parsed: dict) -> list[int]:
    """Returns a sorted list of candidate years to disambiguate between, or
    [] if disambiguation isn't needed. Only triggers when:
    - the user didn't already specify a year themselves, AND
    - the user didn't specify a season/episode (that's TV, not movies), AND
    - results genuinely cluster into 2+ years each with a decent number of
      results (so a single stray "...2011 rip..." typo-title doesn't trigger
      a needless prompt)."""
    if parsed.get("year") or parsed.get("season") is not None:
        return []
    counts = _detect_year_groups(results)
    if len(counts) < 2:
        return []
    total = sum(counts.values())
    # Keep years that make up a meaningful share of the results (not just
    # one stray mis-tagged title) — at least 15% of all results or 2+ hits.
    significant = [y for y, c in counts.items() if c >= 2 or c / total >= 0.15]
    # Need at least 2 *significant* years to actually be ambiguous — e.g. 20
    # results all tagged 2015 plus one stray "...1999 rip..." typo-title
    # has only one significant year (2015), so it's not ambiguous at all.
    if len(significant) < 2:
        return []
    significant.sort(key=lambda y: -counts[y])
    return significant[:4]  # cap the number of choices shown to the user


# =============================================================
# 🚀 /dl COMMAND — interactive
# =============================================================
# Async callbacks `hook(context, chat_id, info)` run after a *show* torrent
# is sent to qBittorrent (info: title, tvmaze_id, quality, season). The
# watchlist module uses it to offer "follow this show?".
ON_SHOW_DOWNLOADED: list = []
# Async callbacks `hook(context, entry, trk)` run after ANY batch from a results
# list was sent, when at least one item made it into qBittorrent (trk["items"]
# have status/hash). downloads_view's 🔁 Replace uses it to delete the slow one.
ON_BATCH_SENT: list = []

PENDING_KEY = "dl_pending"   # context.user_data[PENDING_KEY] = {tag: {...}}


def _new_tag() -> str:
    return secrets.token_hex(3)   # 6 chars → callback stays short


def _trim_pending(pending: dict) -> None:
    """Keep at most 5 pending searches per user (oldest dropped first)."""
    if len(pending) > 5:
        for k in list(pending.keys())[:-5]:
            pending.pop(k, None)


# -------------------------------------------------------------
# 🎞 Quality / 🔊 Audio filters + ↕️ sort (display only)
# -------------------------------------------------------------
# entry["results"] never changes order after the search (selections and
# tappable tracker links are stored as indexes into it); filters and sorts
# only change which indexes are shown, and in what order.
SORT_MODES = [("new", "🆕 Newest added"), ("old", "📅 Oldest added"), ("default", "📋 Default"),
              ("seeds", "🌱 Seeders"), ("system", "🎯 My system"),
              ("size_s", "💾 Smallest"), ("size_l", "💾 Largest")]
DL_DEFAULT_SORT = _env("DL_DEFAULT_SORT", "new")


def _av(r: dict) -> dict:
    if "_av" not in r:
        r["_av"] = mp.parse(r.get("title") or "")
    return r["_av"]


def _view_order(entry: dict) -> list[int]:
    results = entry.get("results", [])
    qf = set(entry.get("qf") or [])
    af = set(entry.get("af") or [])
    src = entry.get("src")
    idxs = [i for i, r in enumerate(results)
            if (not qf or mp.quality_key(_av(r)) in qf)
            and (not af or mp.audio_keys(_av(r)) & af)
            and (src != "px" or is_px_result(r))
            and (src != "fl" or is_freeleech(r))]
    mode = entry.get("sort") or "default"
    seeds = lambda i: int(results[i].get("seeders") or 0)
    size = lambda i: int(results[i].get("size") or 0)
    if mode == "system":
        prof = mp.load_profile()
        sc = {i: mp.system_score(results[i], prof)[0] for i in idxs}
        if entry.get("by_episode"):
            # keep episode order; best fit first inside each episode
            idxs.sort(key=lambda i: (_ep_bucket(results[i]), -sc[i]))
        else:
            idxs.sort(key=lambda i: -sc[i])
    elif mode == "seeds":
        idxs.sort(key=lambda i: (_ep_bucket(results[i]) if entry.get("by_episode") else (), -seeds(i)))
    elif mode == "size_s":
        idxs.sort(key=lambda i: (_ep_bucket(results[i]) if entry.get("by_episode") else (), size(i)))
    elif mode == "size_l":
        idxs.sort(key=lambda i: (_ep_bucket(results[i]) if entry.get("by_episode") else (), -size(i)))
    elif mode in ("new", "old"):
        pub = lambda i: float(results[i].get("published") or 0)
        sign = -1 if mode == "new" else 1
        # undated results last either way; per episode in episode view
        idxs.sort(key=lambda i: (_ep_bucket(results[i]) if entry.get("by_episode") else (),
                                 pub(i) == 0, sign * pub(i)))
    return idxs


def _ep_bucket(r: dict) -> tuple:
    g = _episode_group(r.get("title") or "")
    if g is None:
        return (0, 0, 0)
    return (1, g[0], 0) if g[2] == 0 and g[1] == 0 else (2, g[0], g[1])


def _filter_summary(entry: dict) -> str:
    bits = []
    if entry.get("src") == "px":
        bits.append("🔐 PrivIndex only")
    elif entry.get("src") == "fl":
        bits.append("🆓 Freeleech only")
    qf, af = entry.get("qf") or [], entry.get("af") or []
    if qf:
        names = dict(mp.QUALITY_KEYS)
        bits.append("🎞 " + ", ".join(names[k].split(" ·")[0] for k in qf if k in names))
    if af:
        names = dict(mp.AUDIO_KEYS)
        bits.append("🔊 " + ", ".join(names[k].split(" (")[0] for k in af if k in names))
    mode = entry.get("sort") or "default"
    if mode != "default":
        bits.append("↕️ " + dict(SORT_MODES)[mode].split(" ", 1)[1]
                    + (f" ({mp.short_label()})" if mode == "system" else ""))
    return " · ".join(bits)


def _counts(entry: dict, kind: str) -> dict[str, int]:
    """How many results each filter value would show (given the OTHER filter)."""
    out: dict[str, int] = {}
    qf, af = set(entry.get("qf") or []), set(entry.get("af") or [])
    for r in entry.get("results", []):
        info = _av(r)
        if kind == "q":
            if af and not (mp.audio_keys(info) & af):
                continue
            k = mp.quality_key(info)
            out[k] = out.get(k, 0) + 1
        else:
            if qf and mp.quality_key(info) not in qf:
                continue
            for k in mp.audio_keys(info):
                out[k] = out.get(k, 0) + 1
    return out


def _filter_view(tag: str, entry: dict, kind: str) -> tuple[str, InlineKeyboardMarkup]:
    keys = mp.QUALITY_KEYS if kind == "q" else mp.AUDIO_KEYS
    field = "qf" if kind == "q" else "af"
    chosen = set(entry.get(field) or [])
    counts = _counts(entry, kind)
    title = "🎞 <b>Quality</b>" if kind == "q" else "🔊 <b>Audio</b>"
    text = (f"{title} — tap to show only those (several allowed), or <b>All</b>.\n"
            f"<i>Numbers = matching results.</i>")
    rows, row = [], []
    for k, name in keys:
        n = counts.get(k, 0)
        if not n and k not in chosen:
            continue
        row.append(InlineKeyboardButton(f"{'✅' if k in chosen else '⬜'} {name.split(' (')[0]} ({n})",
                                        callback_data=f"dl:f:{tag}:{kind}:{k}"))
        if len(row) == 2:
            rows.append(row); row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton(("✅ " if not chosen else "") + "All", callback_data=f"dl:f:{tag}:{kind}:*"),
                 InlineKeyboardButton("✔️ Show results", callback_data=f"dl:g:{tag}:0")])
    return text, InlineKeyboardMarkup(rows)


def _sort_view(tag: str, entry: dict) -> tuple[str, InlineKeyboardMarkup]:
    cur = entry.get("sort") or "default"
    text = ("↕️ <b>Sort results</b>\n\n"
            f"🎯 <b>My system</b> ranks releases for <b>{html.escape(mp.short_label())}</b> — "
            "resolution/HDR your TV shows, audio your sound system decodes, size limits, then seeders.\n"
            "<i>Edit your system with 🛠 below or /avprofile.</i>")
    rows = [[InlineKeyboardButton(("● " if k == cur else "") + n, callback_data=f"dl:o:{tag}:{k}")]
            for k, n in SORT_MODES]
    rows.append([InlineKeyboardButton("🛠 Edit my system", callback_data="av:open"),
                 InlineKeyboardButton("⬅️ Back", callback_data=f"dl:g:{tag}:{entry.get('page', 0)}")])
    return text, InlineKeyboardMarkup(rows)


def _build_results_view(tag: str, entry: dict) -> tuple[str, InlineKeyboardMarkup]:
    """Render the (paginated) results list for a pending search. Mutates
    entry["page"] in place after clamping it to a valid range.

    Picking works like a shopping list: tapping a result's tracker name
    toggles it in entry["selected"] (kept across pages); the 📥 button
    then sends everything selected to qBittorrent in one go."""
    results = entry.get("results", [])
    selected: list[int] = [i for i in entry.setdefault("selected", []) if 0 <= i < len(results)]
    entry["selected"] = selected
    sel_set = set(selected)
    sent_set = set(entry.get("sent") or [])
    order = _view_order(entry)
    total = len(order)
    total_pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(0, min(entry.get("page", 0), total_pages - 1))
    entry["page"] = page

    start = page * PAGE_SIZE
    page_idx = order[start:start + PAGE_SIZE]
    base_query = entry.get("query", "")
    sort_mode = entry.get("sort") or "default"
    prof = mp.load_profile() if sort_mode == "system" else None

    if entry.get("order_txt") and sort_mode == "default":   # a list's own order (🏹 Hunt)
        order_txt = "<i>" + html.escape(entry["order_txt"])
    elif sort_mode == "system":
        order_txt = ("<i>By episode · best fit for your system first in each" if entry.get("by_episode")
                     else "<i>Best fit for your system first")
    elif sort_mode in ("seeds", "size_s", "size_l", "new", "old"):
        order_txt = "<i>" + dict(SORT_MODES)[sort_mode].split(" ", 1)[1] + (" · per episode" if entry.get("by_episode") else "")
    elif entry.get("by_episode"):
        order_txt = "<i>By episode (E01, E02, …) · best-seeded first in each"
    elif (entry.get("parsed") or {}).get("season_pack"):
        order_txt = "<i>Season packs first, then by seeders"
    else:
        order_txt = "<i>Sorted by seeders"
    lines = [f"📡 <b>Results for:</b> {html.escape(base_query)}",
             order_txt + (f" · {total} of {len(results)} shown" if total != len(results)
                          else f" · {total} match(es)")
             + (f" · page {page + 1}/{total_pages}" if total_pages > 1 else "")
             + "</i>"]
    for note in entry.get("notes") or []:
        lines.append(f"<i>ℹ️ {html.escape(note)}</i>")
    priv = private_counts(results)
    if priv:
        pub = public_count(results)
        lines.append("🔐 " + " · ".join(f"<b>{n}</b> from <b>{html.escape(k)}</b>" for k, n in priv)
                     + " <i>(private: seed it)</i>"
                     + (f" · 🌐 <b>{pub}</b> public" + (" <i>(no seeding, removed from the offsite box once "
                                                         "on the Pi)</i>" if offsite_adds_on() else "")
                        if pub else ""))
    n_fl = sum(1 for r in results if is_freeleech(r))
    if n_fl and not entry.get("freeleech_view"):
        lines.append(f"🆓 <b>{n_fl}</b> freeleech <i>(doesn't count against your ratio, still seed it)</i>")
    mt = entry.get("media_type")
    if mt == "audiobook":
        lines.append(f"<i>🎧 Audiobook → <code>{html.escape(entry.get('save_path') or '')}</code></i>")
    if mt in MEDIA_TYPES:
        lines.append(f"<i>{_media_icon(mt)} → <code>{html.escape(entry.get('save_path') or '')}</code>"
                     + (f" · {html.escape(entry['detected'])}" if entry.get("detected") else "") + "</i>")
    fs = _filter_summary(entry)
    if fs:
        lines.append(f"<i>🔎 {html.escape(fs, quote=False)}</i>")
    lines.append("")
    if not order:
        lines.append("😶 <i>No results match these filters — change 🎞 Quality / 🔊 Audio"
                     + (" or tap 🌐 All trackers" if entry.get("src") in ("px", "fl") else "") + ".</i>")
    bot_username = entry.get("bot_username") or ""
    prev_group = None
    for idx in page_idx:
        r = results[idx]
        if entry.get("by_episode"):
            grp = _group_label(r)
            if grp != prev_group:
                lines.append(f"<b>━━ {grp} ━━</b>")
                prev_group = grp
        lines.append(format_result(idx + 1, r, _pick_link(bot_username, tag, idx),
                                   selected=idx in sel_set, sent=idx in sent_set, profile=prof))
    lines.append("")
    if selected:
        size = sum(int(results[i].get("size") or 0) for i in selected)
        lines.append(f"🧺 <b>Selected {len(selected)}</b> · 💾 {_human_size(size)}")
        for i in sorted(selected, key=lambda i: _episode_sort_key(results[i].get("title") or ""))[:15]:
            lines.append(f"  ✅ <b>#{i + 1}</b> {_episode_tag(results[i].get('title') or '')}"
                         f"{html.escape((results[i].get('title') or '?')[:60])}")
        if len(selected) > 15:
            lines.append(f"  <i>… and {len(selected) - 15} more</i>")
    if sent_set:
        lines.append("<i>📤 = already sent to qBittorrent</i>")
    if bot_username:
        lines.append("👉 Tap a <b>tracker name</b> to add it to (or remove it from) your list"
                     + (", then tap 📥 below." if selected else "."))
    else:
        lines.append("Tap a number to add it to your list, then 📥 below.")
    text = "\n".join(lines)

    rows: list[list[InlineKeyboardButton]] = []
    if not bot_username:
        # No deep links possible (bot username unknown) → toggle buttons.
        row: list[InlineKeyboardButton] = []
        for idx in page_idx:
            mark = "✅" if idx in sel_set else "➕"
            row.append(InlineKeyboardButton(f"{mark} {idx + 1}", callback_data=f"dl:b:{tag}:{idx}"))
            if len(row) == 4:
                rows.append(row); row = []
        if row:
            rows.append(row)
    if selected:
        rows.append([InlineKeyboardButton(f"📥 Download {len(selected)} selected",
                                          callback_data=f"dl:d:{tag}")])
    qn, an = len(entry.get("qf") or []), len(entry.get("af") or [])
    if mt != "audiobook":
      rows.append([
        InlineKeyboardButton("🎞 Quality" + (f" ({qn})" if qn else ""), callback_data=f"dl:F:{tag}:q"),
        InlineKeyboardButton("🔊 Audio" + (f" ({an})" if an else ""), callback_data=f"dl:F:{tag}:a"),
        InlineKeyboardButton("↕️ " + ("Sort" if sort_mode == "default" else dict(SORT_MODES)[sort_mode].split(" ", 1)[1]),
                             callback_data=f"dl:O:{tag}"),
      ])
      if sort_mode in ("new", "old"):
        flip = "old" if sort_mode == "new" else "new"
        rows[-1].append(InlineKeyboardButton("⇅ " + ("Oldest first" if flip == "old" else "Newest first"),
                                             callback_data=f"dl:o:{tag}:{flip}"))
    # 🔐 PrivIndex only / 🆓 Freeleech only ↔ 🌐 All trackers: only when they'd change the list
    n_px = sum(1 for r in results if is_px_result(r))
    if entry.get("src") in ("px", "fl"):
        rows.append([InlineKeyboardButton(f"🌐 All trackers ({len(results)})", callback_data=f"dl:S:{tag}:all")])
    else:
        src_row = []
        if n_px and n_px < len(results):
            src_row.append(InlineKeyboardButton(f"🔐 PrivIndex only ({n_px})", callback_data=f"dl:S:{tag}:px"))
        if n_fl and n_fl < len(results):
            src_row.append(InlineKeyboardButton(f"🆓 Freeleech only ({n_fl})", callback_data=f"dl:S:{tag}:fl"))
        if src_row:
            rows.append(src_row)
    if order:
        try:
            import ai_torrents   # lazy: ai_torrents imports this module
            rows.append([ai_torrents.pick_button(tag)])
        except Exception:  # noqa: BLE001 — AI pick is optional
            pass
    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀️ Prev", callback_data=f"dl:g:{tag}:{page - 1}"))
    if page < total_pages - 1:
        nav.append(InlineKeyboardButton("▶️ Next", callback_data=f"dl:g:{tag}:{page + 1}"))
    if nav:
        rows.append(nav)
    if mt in MEDIA_TYPES:
        rows.append([InlineKeyboardButton(f"🔄 Wrong type — it's a {_media_icon(_other_media(mt))}",
                                          callback_data=f"dl:M:{tag}")])
    bottom = [InlineKeyboardButton("❌ Cancel", callback_data=f"dl:x:{tag}")]
    if selected:
        bottom.insert(0, InlineKeyboardButton("🧹 Clear", callback_data=f"dl:z:{tag}"))
    rows.append(bottom)
    return text, InlineKeyboardMarkup(rows)


_EP_TAG_RE = re.compile(r"\bs(\d{1,2})\s*e(\d{1,3})(?:\s*[-~]\s*e?(\d{1,3}))?", re.IGNORECASE)


def _episode_sort_key(title: str) -> tuple:
    m = _EP_TAG_RE.search(title or "")
    if m:
        return (0, int(m.group(1)), int(m.group(2)), title)
    m = re.search(r"\bs(\d{1,2})(?!\d)|season[\s._-]*(\d{1,2})", title or "", re.IGNORECASE)
    if m:
        return (0, int(m.group(1) or m.group(2)), 0, title)
    return (1, 0, 0, title)


def _episode_tag(title: str) -> str:
    """'<code>S03E05</code> ' / '<code>S03 pack</code> ' prefix, or '' for movies."""
    m = _EP_TAG_RE.search(title or "")
    if m:
        tag = f"S{int(m.group(1)):02d}E{int(m.group(2)):02d}"
        if m.group(3):
            tag += f"-E{int(m.group(3)):02d}"
        return f"<code>{tag}</code> "
    m = re.search(r"\bs(\d{1,2})(?!\d)|season[\s._-]*(\d{1,2})", title or "", re.IGNORECASE)
    if m:
        return f"<code>S{int(m.group(1) or m.group(2)):02d} pack</code> "
    return ""


DL_RESULTS_PER_EPISODE = int(_env("DL_RESULTS_PER_EPISODE", "3"))


def _episode_group(title: str) -> tuple[int, int, int] | None:
    """(season, first_episode, kind) — kind 0 = season pack / multi-ep, 1 = single
    episode. None when the title carries no season tag (movies, complete packs)."""
    m = _EP_TAG_RE.search(title or "")
    if m:
        return (int(m.group(1)), int(m.group(2)), 0 if m.group(3) else 1)
    m = re.search(r"\bs(\d{1,2})(?!\d)|season[\s._-]*(\d{1,2})", title or "", re.IGNORECASE)
    if m:
        return (int(m.group(1) or m.group(2)), 0, 0)
    return None


def order_by_episode(results: list[dict], per_episode: int | None = None,
                     cap: int | None = None) -> list[dict]:
    """Show results in watching order: season packs / complete first, then
    S01E01, S01E02, … — and inside each episode the best-seeded first.
    Keeps at most `per_episode` releases per episode so every episode fits."""
    per_episode = DL_RESULTS_PER_EPISODE if per_episode is None else per_episode
    groups: dict[tuple, list[dict]] = {}
    for r in results:
        g = _episode_group(r.get("title") or "")
        key = (0, 0, 0) if g is None else ((1, g[0], 0) if g[2] == 0 and g[1] == 0
                                            else (2, g[0], g[1]))
        groups.setdefault(key, []).append(r)
    out = []
    for key in sorted(groups):
        rows = sorted(groups[key], key=lambda r: -int(r.get("seeders", 0) or 0))
        limit = per_episode if key[0] == 2 else max(per_episode, 5)
        out += rows[:limit] if limit > 0 else rows
    return out[:cap] if cap else out


def _group_label(r: dict) -> str:
    g = _episode_group(r.get("title") or "")
    if g is None:
        return "📦 Complete / other"
    if g[1] == 0 or g[2] == 0:
        return f"📦 Season {g[0]} pack"
    return f"🎬 S{g[0]:02d}E{g[1]:02d}"


def _toggle_selected(entry: dict, idx: int) -> bool:
    """Toggle result idx in the selection list. Returns True if now selected."""
    sel = entry.setdefault("selected", [])
    if idx in sel:
        sel.remove(idx)
        return False
    sel.append(idx)
    return True


async def _rerender_results(context, tag: str, entry: dict, fallback_chat=None) -> None:
    text, kb = _build_results_view(tag, entry)
    chat_id, message_id = entry.get("chat_id"), entry.get("message_id")
    if chat_id and message_id:
        try:
            await context.bot.edit_message_text(
                text, chat_id=chat_id, message_id=message_id, parse_mode="HTML",
                reply_markup=kb, disable_web_page_preview=True)
            return
        except BadRequest as e:
            if "not modified" in str(e).lower():
                return
            print(f"[dl] results re-render failed ({e}); sending new message")
        except TelegramError as e:
            print(f"[dl] results re-render failed ({e}); sending new message")
    if fallback_chat is not None:
        sent = await fallback_chat.send_message(text, parse_mode="HTML", reply_markup=kb,
                                                disable_web_page_preview=True)
        entry["chat_id"], entry["message_id"] = sent.chat_id, sent.message_id


async def dl_pick_deeplink(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles `/start dlp_<tag>_<idx>` — sent by Telegram when the user taps
    a tracker link in the results list. Deletes the auto-sent /start message
    and toggles that result in the selection list (results message is
    re-rendered in place with a ✅ next to it)."""
    message = update.message
    payload = (context.args[0] if context.args else "")[len(PICK_DEEPLINK_PREFIX):]
    try:
        await message.delete()   # keep the chat clean (bots may delete in private chats)
    except TelegramError:
        pass

    tag, _, idx_s = payload.rpartition("_")
    entry = context.user_data.get(PENDING_KEY, {}).get(tag)
    try:
        idx = int(idx_s)
    except ValueError:
        idx = -1
    if not entry or not (0 <= idx < len(entry.get("results", []))):
        await message.chat.send_message("⚠️ That result list expired. Run /dl again.")
        return
    if entry.get("sending"):
        return  # a batch is being sent from this list right now
    _toggle_selected(entry, idx)
    await _rerender_results(context, tag, entry, fallback_chat=message.chat)


def _build_disambig_view(tag: str, base_query: str, years: list[int]) -> tuple[str, InlineKeyboardMarkup]:
    """Render the "which year did you mean?" prompt for an ambiguous search
    (e.g. "borat" → 2006 vs 2020). Only shown when _needs_disambiguation()
    actually detected 2+ distinct, well-represented years in the results."""
    lines = [
        f"🤔 <b>Multiple matches for:</b> {html.escape(base_query)}",
        "Found results from different years — which one did you mean?",
    ]
    text = "\n".join(lines)

    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for y in years:
        row.append(InlineKeyboardButton(str(y), callback_data=f"dl:y:{tag}:{y}"))
        if len(row) == 2:
            rows.append(row); row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton("📋 Show all", callback_data=f"dl:y:{tag}:0")])
    rows.append([InlineKeyboardButton("❌ Cancel", callback_data=f"dl:x:{tag}")])

    return text, InlineKeyboardMarkup(rows)


DL_FLOW_KEY = "dl_flow_pending"  # context.user_data[DL_FLOW_KEY] = {flow_id: {...}}


def _new_flow_id() -> str:
    return secrets.token_hex(4)


def _trim_flows(flows: dict) -> None:
    if len(flows) > 8:
        for k in list(flows.keys())[:-8]:
            flows.pop(k, None)


def _save_path_for_media(media_type: str | None) -> str:
    if media_type == "audiobook":
        return QBIT_AUDIOBOOKS_PATH
    if media_type == "show":
        return QBIT_SHOWS_PATH
    if media_type == "movie":
        return QBIT_MOVIES_PATH
    return QBIT_SAVE_PATH


def _quality_keyboard(flow_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("1080p (default)", callback_data=f"dl:q:{flow_id}:1080p"),
         InlineKeyboardButton("2160p / 4K", callback_data=f"dl:q:{flow_id}:2160p")],
        [InlineKeyboardButton("720p", callback_data=f"dl:q:{flow_id}:720p"),
         InlineKeyboardButton("Best available", callback_data=f"dl:q:{flow_id}:any")],
        [InlineKeyboardButton("❌ Cancel", callback_data=f"dl:c:{flow_id}")],
    ])


def _media_keyboard(flow_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🎬 Movie", callback_data=f"dl:m:{flow_id}:movie"),
         InlineKeyboardButton("📺 Show", callback_data=f"dl:m:{flow_id}:show")],
        [InlineKeyboardButton("❌ Cancel", callback_data=f"dl:c:{flow_id}")],
    ])


# -------------------------------------------------------------
# 📺 SEASON LOOKUP (TVmaze — free, no API key)
# -------------------------------------------------------------
TVMAZE_URL = _env("TVMAZE_URL", "https://api.tvmaze.com").rstrip("/")
TVMAZE_TIMEOUT = int(_env("TVMAZE_TIMEOUT", "10"))


def _tvmaze_get(path: str):
    status, _, body = _http_request(f"{TVMAZE_URL}{path}", timeout=TVMAZE_TIMEOUT)
    if not (200 <= status < 300):
        raise RuntimeError(f"TVmaze HTTP {status}: {body[:120].decode(errors='replace')}")
    return json.loads(body.decode("utf-8", errors="replace"))


def _show_label(show: dict) -> str:
    year = (show.get("premiered") or "")[:4]
    net = show.get("network") or show.get("webChannel") or {}
    country = ((net.get("country") or {}).get("code")) or ""
    bits = [b for b in (year, net.get("name") or "", country) if b]
    return f"{show.get('name', '?')}" + (f" ({', '.join(bits)})" if bits else "")


def tvmaze_find_shows(title: str, year: int | None = None) -> list[dict]:
    """Return candidate shows for `title`, best first. When several shows
    share exactly the same normalized name (e.g. The Office US/UK), all of
    them are returned so the user can pick; otherwise just the top hit."""
    data = _tvmaze_get("/search/shows?" + urllib.parse.urlencode({"q": title}))
    shows = [d.get("show") or {} for d in data if d.get("show")]
    if not shows:
        return []
    if year:
        by_year = [s for s in shows if (s.get("premiered") or "").startswith(str(year))]
        if by_year:
            return by_year[:1]
    want = _normalize_words(title)
    exact = [s for s in shows if _normalize_words(s.get("name", "")) == want]
    if len(exact) > 1:
        return exact[:5]
    return (exact or shows)[:1]


# -------------------------------------------------------------
# 🎬/📺 movie or show? (decided by the bot, switchable by the user)
# -------------------------------------------------------------
DL_SHOW_WEIGHT_MIN = int(_env("DL_SHOW_WEIGHT_MIN", "60"))          # running / returning shows
DL_SHOW_WEIGHT_MIN_ENDED = int(_env("DL_SHOW_WEIGHT_MIN_ENDED", "90"))  # ended shows


def _norm_name(s: str) -> list[str]:
    """Words of a title with accents stripped ("Shōgun" == "shogun")."""
    import unicodedata
    flat = "".join(c for c in unicodedata.normalize("NFKD", s or "") if not unicodedata.combining(c))
    return _normalize_words(flat.replace("&", " and "))


def detect_media_type(query: str) -> tuple[str, str, dict | None]:
    """Blocking. Returns ("movie"|"show", human reason, tvmaze show or None).

    • SxxEyy / "season 3" in the search  → show
    • a TV show with exactly that name on TVmaze (popular enough, and its
      air years fit the year you typed, if any) → show
    • otherwise → movie
    The guess is always shown with a button to switch it."""
    p = parse_dl_query(query)
    if p.get("season") is not None:
        return "show", "season/episode in your search", None
    try:
        data = _tvmaze_get("/search/shows?" + urllib.parse.urlencode({"q": p["title"]}))
    except Exception as e:
        print(f"[dl] media detection: TVmaze lookup failed: {e}")
        return "movie", "couldn't check TVmaze, guessed movie", None
    want = _norm_name(p["title"])
    exact = [d["show"] for d in data if d.get("show") and _norm_name(d["show"].get("name", "")) == want]
    if not exact:
        return "movie", "no TV show with that name", None
    year = p.get("year")
    if year:
        for sh in exact:
            prem = int((sh.get("premiered") or "0")[:4] or 0)
            end = int((sh.get("ended") or "")[:4] or 9999)
            if prem and prem <= year <= end:
                return "show", f"TV show {_show_label(sh)}", sh
        return "movie", f"{year} doesn't match the TV show's air years", None
    best = max(exact, key=lambda sh: int(sh.get("weight") or 0))
    w = int(best.get("weight") or 0)
    # An ENDED show needs to be very popular to beat a same-name movie
    # (Barbie/The Batman cartoons, Titanic miniseries vs. the films);
    # a show that is still running wins with less.
    ended = (best.get("status") or "") == "Ended"
    need = DL_SHOW_WEIGHT_MIN_ENDED if ended else DL_SHOW_WEIGHT_MIN
    if w >= need:
        return "show", f"TV show {_show_label(best)}", best
    return "movie", f"a less-known {'old ' if ended else ''}TV show shares the name ({_show_label(best)})", None


def _media_icon(mt: str | None) -> str:
    return "📺 Show" if mt == "show" else "🎬 Movie"


def _other_media(mt: str | None) -> str:
    return "movie" if mt == "show" else "show"


def tvmaze_seasons(show_id: int) -> list[dict]:
    """Aired seasons for a show: [{number, year, episodes, airing}]."""
    today = time.strftime("%Y-%m-%d")
    out = []
    for s in _tvmaze_get(f"/shows/{int(show_id)}/seasons"):
        num = s.get("number")
        start = s.get("premiereDate") or ""
        if not num or not start or start > today:
            continue  # specials (0) / not yet premiered
        end = s.get("endDate") or ""
        out.append({
            "number": int(num),
            "year": start[:4],
            "episodes": s.get("episodeOrder"),
            "airing": (not end) or end >= today,
        })
    return out


def _report_bg(where: str, err: BaseException, context=None, bot=None) -> None:
    """Send a swallowed background-task exception to /fix (if loaded)."""
    try:
        import fixer
        fixer.capture_background(where, err, bot or getattr(context, "bot", None))
    except Exception:
        pass


def _profile_quality() -> str:
    """Quality to auto-download at (download-all / follow) when the user didn't
    pick one: the TV's max resolution from the 🎯 My system profile."""
    res = int(mp.load_profile().get("tv_max_res") or 1080)
    return "2160p" if res >= 2160 else "1080p" if res >= 1080 else "720p"


# Set by watchlist.register(): async fn(bot, chat_id, tvmaze_id, quality, follow: bool)
CATCHUP_HOOK = None


def _season_keyboard(flow_id: str, seasons: list[dict], ongoing: bool | None = None) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if CATCHUP_HOOK and seasons and any(s.get("year") for s in seasons):
        if ongoing is None:
            ongoing = any(s.get("airing") for s in seasons)
        rows.append([InlineKeyboardButton(
            "📦🔔 Everything aired + follow new eps" if ongoing else "📦 Everything (all seasons)",
            callback_data=f"dl:s:{flow_id}:-2")])
    row: list[InlineKeyboardButton] = []
    for s in seasons:
        label = f"S{s['number']:02d}"
        if s.get("year"):
            label += f" · {s['year']}"
        if s.get("airing"):
            label += " 🔴"
        row.append(InlineKeyboardButton(label, callback_data=f"dl:s:{flow_id}:{s['number']}"))
        if len(row) == 3:
            rows.append(row); row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton("📦 Complete series", callback_data=f"dl:s:{flow_id}:0"),
                 InlineKeyboardButton("🔎 No season", callback_data=f"dl:s:{flow_id}:-1")])
    rows.append([InlineKeyboardButton("🔄 Wrong — it's a 🎬 movie", callback_data=f"dl:m:{flow_id}:movie"),
                 InlineKeyboardButton("❌ Cancel", callback_data=f"dl:c:{flow_id}")])
    return InlineKeyboardMarkup(rows)


def _season_prompt_text(flow: dict, seasons: list[dict], note: str = "") -> str:
    lines = [f"📺 <b>{html.escape(flow.get('show_label') or flow['query'])}</b>"]
    if flow.get("detected"):
        lines.append(f"<i>Detected as a 📺 show — {html.escape(flow['detected'])}</i>")
    if seasons:
        lines.append(f"<i>{len(seasons)} season(s) found online</i>"
                     + (" · 🔴 = currently airing" if any(s.get("airing") for s in seasons) else ""))
    if note:
        lines.append(f"<i>{html.escape(note)}</i>")
    lines.append("")
    lines.append("No season in your search — which one do you want?\n"
                 "I'll look for a <b>full-season pack</b>.")
    return "\n".join(lines)


async def _ask_season(msg, flow_id: str, flow: dict) -> None:
    """Look up seasons online and show the season picker."""
    flow["season_asked"] = True
    parsed = parse_dl_query(flow["query"])
    await _edit_msg(msg, f"📺 Looking up seasons for <b>{html.escape(parsed['title'])}</b>…",
                    parse_mode="HTML")
    try:
        if flow.get("show_id"):
            shows = [{"id": flow["show_id"]}]
        else:
            shows = await asyncio.to_thread(tvmaze_find_shows, parsed["title"], parsed.get("year"))
        if len(shows) > 1:
            # Same-name shows (e.g. The Office US vs UK) — let the user pick.
            flow["show_choices"] = {str(s["id"]): _show_label(s) for s in shows}
            rows = [[InlineKeyboardButton(f"📺 {_show_label(s)}"[:60],
                                          callback_data=f"dl:t:{flow_id}:{s['id']}")]
                    for s in shows]
            rows.append([InlineKeyboardButton("🔄 It's a 🎬 movie", callback_data=f"dl:m:{flow_id}:movie"),
                         InlineKeyboardButton("❌ Cancel", callback_data=f"dl:c:{flow_id}")])
            await _edit_msg(msg, "🤔 Several shows match — which one?",
                            reply_markup=InlineKeyboardMarkup(rows))
            return
        if not shows:
            raise RuntimeError("show not found")
        show = shows[0]
        if show.get("name"):
            flow["show_label"] = _show_label(show)
        flow["show_id"] = show["id"]
        seasons = await asyncio.to_thread(tvmaze_seasons, show["id"])
        if not seasons:
            raise RuntimeError("no aired seasons listed")
        # "Still running" comes from the SHOW status, not the last season's dates:
        # between seasons (e.g. renewed, next season not announced) a show
        # has no airing season but is still worth following.
        status = show.get("status")
        if status is None:
            try:
                status = (await asyncio.to_thread(_tvmaze_get, f"/shows/{int(show['id'])}")).get("status")
            except Exception:
                status = None
        flow["airing"] = (status in ("Running", "To Be Determined", "In Development")) if status \
            else any(s.get("airing") for s in seasons)
        await _edit_msg(msg, _season_prompt_text(flow, seasons), parse_mode="HTML",
                        reply_markup=_season_keyboard(flow_id, seasons, flow["airing"]))
    except Exception as e:
        print(f"[dl] season lookup failed for {parsed['title']!r}: {e!r}")
        generic = [{"number": n} for n in range(1, 10)]
        await _edit_msg(
            msg, _season_prompt_text(flow, [], note="Couldn't fetch season list online — pick manually."),
            parse_mode="HTML", reply_markup=_season_keyboard(flow_id, generic))


async def _edit_msg(msg, text: str, **kwargs) -> None:
    try:
        await msg.edit_text(text, **kwargs)
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            print(f"[dl] edit failed: {e}")
    except TelegramError as e:
        print(f"[dl] edit failed: {e}")


async def _advance_flow(msg, context: ContextTypes.DEFAULT_TYPE, flow_id: str, flow: dict) -> None:
    """Ask for whatever the wizard is still missing, then start the search.
    Order: movie/show → season (shows without Sxx) → quality → search."""
    if flow.get("media_type") == "audiobook":
        flow["quality"] = "any"
        context.user_data.get(DL_FLOW_KEY, {}).pop(flow_id, None)
        _start_search(msg, context, flow)
        return
    if flow.get("media_type") not in MEDIA_TYPES:
        await _edit_msg(
            msg,
            "📂 Is this a <b>movie</b> or a <b>show</b>?\n"
            "This decides save path:\n"
            f"• movie → <code>{html.escape(QBIT_MOVIES_PATH)}</code>\n"
            f"• show → <code>{html.escape(QBIT_SHOWS_PATH)}</code>",
            parse_mode="HTML", reply_markup=_media_keyboard(flow_id))
        return
    if (flow["media_type"] == "show" and flow.get("season") is None
            and not flow.get("season_asked")):
        await _ask_season(msg, flow_id, flow)
        return
    if not flow.get("quality"):
        # No quality question any more — search everything and let the
        # 🎞 Quality / 🔊 Audio / ↕️ Sort buttons on the results do the rest.
        flow["quality"] = "any"
    context.user_data.get(DL_FLOW_KEY, {}).pop(flow_id, None)
    if flow.get("catchup") and CATCHUP_HOOK and flow.get("show_id"):
        airing = flow.get("airing", True)
        await _edit_msg(msg, f"📦 Getting every aired episode of <b>{html.escape(flow.get('show_label') or flow['query'])}</b>"
                             " — progress below 👇", parse_mode="HTML")
        context.application.create_task(CATCHUP_HOOK(
            context.bot, msg.chat_id, int(flow["show_id"]),
            flow["quality"] if flow.get("quality") not in (None, "", "any") else _profile_quality(),
            bool(airing)))
        return
    _start_search(msg, context, flow)


# -------------------------------------------------------------
# 🔎 SEARCH WITH LIVE HEARTBEAT
# -------------------------------------------------------------
DL_HEARTBEAT_SECONDS = max(2, int(_env("DL_HEARTBEAT_SECONDS", "3")))
DL_SEARCH_MAX_WAIT = int(_env("DL_SEARCH_MAX_WAIT", str(SEARCH_TIMEOUT + 15)))
ACTIVE_SEARCHES: dict[str, dict] = {}   # sid -> {"search", "action", "event"}
_CLOCKS = "🕐🕑🕒🕓🕔🕕🕖🕗🕘🕙🕚🕛"


def _plan_search(flow: dict) -> tuple[dict, list[str], list[str] | None, str]:
    """Return (parsed, jackett_queries, must_words, human_label)."""
    parsed = parse_dl_query(flow["query"])
    quality = flow.get("quality") or "1080p"
    parsed["media_type"] = flow.get("media_type")
    parsed["quality"] = quality
    title = parsed["title"]
    show_name = flow.get("show_label") or title
    q_label = "all qualities" if quality == "any" else quality

    season = flow.get("season") if flow.get("season") is not None else parsed.get("season")
    if season is not None and season >= 0 and parsed.get("episode") is None:
        must = _normalize_words(title)
        if season == 0:
            parsed.update(season=None, complete=True)
            return (parsed, [f"{title} complete series", f"{title} complete"], must,
                    f"{show_name} · complete series · {q_label}")
        parsed.update(season=season, season_pack=True)
        return (parsed, [f"{title} S{season:02d}", f"{title} Season {season}"], must,
                f"{show_name} · Season {season} pack · {q_label}")

    if flow.get("media_type") == "audiobook":
        q = flow["query"].strip()
        parsed.update(title=q, season=None, episode=None, year=None)
        return parsed, [q], None, f"🎧 {q} · audiobooks"
    search_query = parsed["search_query"]
    if quality != "any" and quality not in search_query.lower():
        search_query = f"{search_query} {quality}"
    return parsed, [search_query], None, f"{search_query} · {flow.get('media_type') or '?'}"


def _site_line(name: str, state: str, count: int) -> str:
    """One site on the search card: "✅ Knaben: <b>89</b>"."""
    return {"ok": f"✅ {name}: <b>{count}</b>", "empty": f"➖ {name}: nothing",
            "error": f"⚠️ {name}: no answer"}.get(state, f"⏳ {name}…")


def _progress_text(label: str, sites: list[tuple[str, str, int]], found: int, elapsed: int, tick: int = 0) -> str:
    """The card while /dl searches. sites: (name as HTML, "pending"|"ok"|"empty"|"error", torrents found
    there); found: different torrents in all. One that is on two sites counts on both lines and once
    in the total, so the card says how many those are and the numbers add up."""
    total, finished = len(sites), sum(1 for _, st, _ in sites if st != "pending")
    filled = round(10 * finished / total) if total else 10
    dups = sum(n for _, _, n in sites) - found
    text = (f"🔎 <b>Searching…</b>  {_CLOCKS[tick % len(_CLOCKS)]} {elapsed}s\n"
            f"<i>{html.escape(label)}</i>\n\n"
            f"{'▰' * filled}{'▱' * (10 - filled)}  {finished} of {total} sites answered\n\n"
            + "\n".join(_site_line(*x) for x in sites)
            + f"\n\n📦 <b>{found}</b> torrent{'' if found == 1 else 's'} so far"
            + (f" <i>({dups} repeat{'' if dups == 1 else 's'} left out)</i>" if dups > 0 else ""))
    if elapsed >= 10:
        text += (f"\n<i>A slow site can take up to {SEARCH_TIMEOUT}s."
                 + (" ⚡ shows what's here now.</i>" if found else "</i>"))
    return text


def _render_progress(label: str, search: JackettSearch, tick: int, sid: str):
    found = len(search.results_so_far())
    sites = []
    for ind in search.indexers:
        name = html.escape(indexer_name(ind))
        sites.append((f"🔐 <b>{name}</b>" if is_private_indexer(ind) else name, search.status[ind], search.counts[ind]))
    text = _progress_text(label, sites, found, search.elapsed, tick)
    rows = []
    if found:
        rows.append([InlineKeyboardButton(f"⚡ Show {found} result(s) now", callback_data=f"dl:n:{sid}")])
    rows.append([InlineKeyboardButton("❌ Cancel search", callback_data=f"dl:k:{sid}")])
    return text, InlineKeyboardMarkup(rows)


def _start_search(msg, context: ContextTypes.DEFAULT_TYPE, flow: dict) -> None:
    """Run the search in the background so the bot stays responsive (and
    the ⚡/❌ buttons on the heartbeat message can be handled meanwhile)."""
    context.application.create_task(_execute_dl_search(msg, context, flow))


async def _execute_dl_search(msg, context: ContextTypes.DEFAULT_TYPE, flow: dict) -> None:
    try:
        await _run_dl_search(msg, context, flow)
    except Exception as e:
        print(f"[dl] search crashed: {e!r}")
        _report_bg("/dl search", e, context)
        await _edit_msg(msg, f"❌ Search failed: <code>{html.escape(repr(e))}</code>",
                        parse_mode="HTML")


async def _run_dl_search(msg, context: ContextTypes.DEFAULT_TYPE, flow: dict) -> None:
    if not JACKETT_API_KEY:
        await _edit_msg(msg, "❌ JACKETT_API_KEY is not configured.")
        return
    parsed, queries, must_words, label = _plan_search(flow)
    media_type = parsed.get("media_type")
    await asyncio.to_thread(refresh_configured_indexers)
    quality = parsed.get("quality")

    is_ab = media_type == "audiobook"
    search = JackettSearch(queries, must_words=must_words,
                           categories=AB_CATEGORIES if is_ab else None)
    sid = secrets.token_hex(3)
    ctl = {"search": search, "action": None, "event": asyncio.Event()}
    ACTIVE_SEARCHES[sid] = ctl
    search.start()
    dbg_queries = " | ".join(queries)
    print(f"[dl] search sid={sid} queries=[{dbg_queries}] indexers={search.indexers}")

    tick = 0
    last_edit = 0.0
    loop = asyncio.get_running_loop()
    try:
        while not search.done and ctl["action"] is None and search.elapsed < DL_SEARCH_MAX_WAIT:
            now = loop.time()
            if now - last_edit >= DL_HEARTBEAT_SECONDS:
                text, kb = _render_progress(label, search, tick, sid)
                await _edit_msg(msg, text, parse_mode="HTML", reply_markup=kb)
                last_edit = now
                tick += 1
            ev_task = asyncio.create_task(ctl["event"].wait())
            pending = [t for t in search._tasks if not t.done()]
            await asyncio.wait(pending + [ev_task], timeout=DL_HEARTBEAT_SECONDS,
                               return_when=asyncio.FIRST_COMPLETED)
            ev_task.cancel()
    finally:
        search.stop()
        ACTIVE_SEARCHES.pop(sid, None)

    if ctl["action"] == "cancel":
        await _edit_msg(msg, "❌ Search cancelled.")
        return

    still_pending = [i for i, s in search.status.items() if s == "pending"]
    raw = search.results_so_far()
    print(f"[dl] sid={sid} finished in {search.elapsed}s: {len(raw)} raw result(s), "
          f"pending={still_pending}")

    if not raw:
        await _edit_msg(msg, f"❌ No results found for <b>{html.escape(label)}</b> "
                             f"({search.elapsed}s).", parse_mode="HTML")
        return

    notes: list[str] = []
    cap = MAX_TOTAL_RESULTS if quality not in (None, "", "any") else max(MAX_TOTAL_RESULTS, 80)
    results = _filter_and_sort(raw, parsed, min_seeders=AB_MIN_SEEDERS if is_ab else None)[:cap]
    if not results and parsed.get("season_pack"):
        # No full-season packs — fall back to individual episodes of that season.
        parsed_eps = dict(parsed, season_pack=False)
        results = _filter_and_sort(raw, parsed_eps)[:cap]
        if results:
            notes.append(f"No full-season packs found — showing individual "
                         f"S{parsed['season']:02d} episodes.")
            parsed = parsed_eps
    if not results:
        await _edit_msg(
            msg, f"❌ No results actually matching <b>{html.escape(label)}</b> were found "
                 f"(min seeders {AB_MIN_SEEDERS if is_ab else DL_MIN_SEEDERS})."
                 + ("\n<i>Log in to BookIndex with /trackers for far more audiobooks.</i>"
                    if is_ab and "bookindex" not in (_configured_cache.get("private") or ()) else ""),
            parse_mode="HTML")
        return
    by_episode = False
    if media_type == "show" and parsed.get("episode") is None:
        if parsed.get("season_pack"):
            # Season picked: packs first, then that season's single episodes in order.
            packs = _filter_and_sort(raw, parsed)
            eps = _filter_and_sort(raw, dict(parsed, season_pack=False))
            pack_keys = {_result_dedupe_key(r) for r in packs}
            eps = [r for r in eps if _result_dedupe_key(r) not in pack_keys
                   and (_episode_group(r.get("title") or "") or (0, 0, 0))[2] == 1]
            if len(eps) >= 2:
                by_episode = True
                results = order_by_episode(packs, cap=5) + order_by_episode(eps, cap=60)
        else:
            full = _filter_and_sort(raw, parsed)
            if sum(1 for r in full if (_episode_group(r.get("title") or "") or (0, 0, 0))[2] == 1) >= 2:
                by_episode = True
                # re-rank from the full filtered list so no episode is lost to the cap
                results = order_by_episode(full, cap=max(cap, 60))
    if still_pending:
        notes.append(f"Stopped early: {len(still_pending)} of {len(search.indexers)} sites hadn't answered.")
    notes.append(f"Searched {len(search.indexers)} sites in {search.elapsed}s: {len(raw)} torrents, "
                 f"{len(results)} fit.")

    tag = _new_tag()
    pending_map = context.user_data.setdefault(PENDING_KEY, {})
    entry = {
        "query": (label.replace(" pack ·", " · packs + episodes ·") if by_episode else label)
        if (flow.get("season") or 0) > 0 or parsed.get("complete") else flow["query"],
        "parsed": parsed,
        "results": results,
        "full_results": results,
        "page": 0,
        "media_type": media_type,
        "quality": quality,
        "save_path": _save_path_for_media(media_type),
        "notes": notes,
        "by_episode": by_episode,
        "detected": flow.get("detected") or "",
        "sort": DL_DEFAULT_SORT if DL_DEFAULT_SORT in dict(SORT_MODES) else "default",
        "qf": [], "af": [],
        # Used by the tappable tracker links (deep link → confirm card that
        # edits this same results message in place).
        "bot_username": getattr(context.bot, "username", "") or "",
        "tvmaze_id": flow.get("show_id"),
        "show_title": parsed.get("title"),
        "chat_id": getattr(msg, "chat_id", None),
        "message_id": getattr(msg, "message_id", None),
    }
    pending_map[tag] = entry
    _trim_pending(pending_map)

    years = [] if parsed.get("complete") or is_ab else _needs_disambiguation(results, parsed)
    if years:
        text, kb = _build_disambig_view(tag, flow["query"], years)
        await _edit_msg(msg, text, parse_mode="HTML", reply_markup=kb)
        return

    text, kb = _build_results_view(tag, entry)
    await _edit_msg(msg, text, parse_mode="HTML", reply_markup=kb,
                    disable_web_page_preview=True)
    # Optional hook for flows started by other modules (e.g. discover.py's
    # 🤖 auto-download): called once the results are on screen.
    hook = flow.get("on_results")
    if hook:
        context.application.create_task(hook(context, msg, tag, entry))


async def ab_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/ab <title or author> — audiobook search (BookIndex when logged in via /trackers)."""
    query = " ".join(context.args).strip()
    if not query:
        await update.message.reply_text(
            "Usage: <code>/ab &lt;title or author&gt;</code>\n"
            "e.g. <code>/ab project hail mary</code>, <code>/ab brandon sanderson</code>\n"
            f"Saved to <code>{html.escape(QBIT_AUDIOBOOKS_PATH)}</code>.", parse_mode="HTML")
        return
    flows = context.user_data.setdefault(DL_FLOW_KEY, {})
    flow_id = _new_flow_id()
    flow = {"query": query, "quality": "any", "media_type": "audiobook",
            "season": None, "season_asked": True, "detected": "audiobook search"}
    flows[flow_id] = flow
    _trim_flows(flows)
    msg = await update.message.reply_text(f"🎧 <b>Audiobook search</b>\n\nQuery: <b>{html.escape(query)}</b>",
                                          parse_mode="HTML")
    await _advance_flow(msg, context, flow_id, flow)


async def dl_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = " ".join(context.args).strip()
    if not query:
        await update.message.reply_text(
            "Usage: <code>/dl &lt;search&gt;</code>\n"
            "e.g. <code>/dl ted lasso</code> (I'll ask for the season), "
            "<code>/dl ted lasso s03</code>, <code>/dl dune 2021 2160p</code>",
            parse_mode="HTML")
        return

    parsed = parse_dl_query(query)
    flows = context.user_data.setdefault(DL_FLOW_KEY, {})
    flow_id = _new_flow_id()
    flow = {
        "query": query,
        "quality": parsed.get("quality") or None,
        "media_type": parsed.get("media_type") or None,
        "season": None,
        # Season already in the query (e.g. "ted lasso s03") → don't ask again.
        "season_asked": parsed.get("season") is not None,
    }
    flows[flow_id] = flow
    _trim_flows(flows)

    msg = await update.message.reply_text(
        f"🎯 <b>Download setup</b>\n\nQuery: <b>{html.escape(query)}</b>\n"
        "<i>🔎 Checking whether it's a movie or a show…</i>",
        parse_mode="HTML",
    )
    if flow["media_type"] not in MEDIA_TYPES:
        try:
            mt, why, show = await asyncio.to_thread(detect_media_type, query)
        except Exception as e:
            print(f"[dl] media detection failed: {e!r}")
            mt, why, show = None, "", None
        if mt:
            flow["media_type"], flow["detected"] = mt, why
            if show and not flow.get("show_id"):
                flow["show_id"], flow["show_label"] = show["id"], _show_label(show)
            print(f"[dl] {query!r} detected as {mt} ({why})")
    await _advance_flow(msg, context, flow_id, flow)


# =============================================================
# 🎛 CALLBACK HANDLER  (pattern: ^dl:)
# =============================================================
async def _safe_answer(query) -> None:
    """query.answer() raises telegram.error.BadRequest ("Query is too old
    and response timeout expired or query id is invalid") when the callback
    query has expired — e.g. the bot process restarted and the user tapped
    a button on an inline keyboard from before the restart. That's not a
    real error worth crashing the handler over, so swallow it quietly."""
    try:
        await query.answer()
    except BadRequest as e:
        print(f"[dl_callback] query.answer() failed (stale/expired callback "
              f"query, ignoring): {e}")
    except TelegramError as e:
        print(f"[dl_callback] query.answer() unexpected TelegramError (ignoring): {e}")


async def _safe_edit(query, text: str, **kwargs) -> None:
    """Edit the callback's message, falling back to a plain reply if the
    edit itself fails (e.g. same stale-callback / "message can't be edited"
    situations as above) instead of raising and crashing the handler."""
    try:
        await query.edit_message_text(text, **kwargs)
    except BadRequest as e:
        print(f"[dl_callback] edit_message_text failed ({e}); replying instead")
        try:
            await query.message.reply_text(text, **kwargs)
        except TelegramError as e2:
            print(f"[dl_callback] fallback reply_text also failed (giving up): {e2}")
    except TelegramError as e:
        print(f"[dl_callback] edit_message_text unexpected TelegramError: {e}")


# =============================================================
# 📥 BATCH SEND + LIVE TRACKING (metadata rescue)
# =============================================================
# After the user taps 📥, every selected result is sent (and verified) one
# by one, then the same message turns into a small live tracker so a torrent
# that sits on "fetching metadata" is noticed right away instead of being
# reported as ✅ and silently stuck:
#   • after DL_META_RESCUE_SECONDS on metaDL → push extra public trackers +
#     re-announce (most "stuck on metadata" magnets just have dead trackers)
#   • after DL_META_STUCK_SECONDS → flagged ⚠️ with a "remove & pick another"
#     button (the rest of the list keeps going)
# Tracking ends once everything has metadata (or after DL_TRACK_MAX_SECONDS).
DL_TRACK_INTERVAL = max(3, int(_env("DL_TRACK_INTERVAL", "5")))
DL_TRACK_MAX_SECONDS = int(_env("DL_TRACK_MAX_SECONDS", "600"))
DL_META_RESCUE_SECONDS = int(_env("DL_META_RESCUE_SECONDS", "45"))
DL_META_STUCK_SECONDS = int(_env("DL_META_STUCK_SECONDS", "180"))
_META_STATES = {"metaDL", "forcedMetaDL"}


def _no_metadata(t: dict) -> bool:
    """True while qBit doesn't know the torrent's files yet — metaDL, but also
    a magnet that is queued/paused/stalled before its metadata arrived (size -1)."""
    if not t:
        return False
    if (t.get("state") or "") in _META_STATES:
        return True
    if "has_metadata" in t:          # qBit 5.x reports it directly
        return not t["has_metadata"]
    return int(t.get("total_size") if t.get("total_size") is not None else (t.get("size") or 0)) <= 0


def _fmt_dur(sec: float) -> str:
    sec = int(max(0, sec))
    if sec < 60:
        return f"{sec}s"
    if sec < 3600:
        return f"{sec // 60}m{sec % 60:02d}s"
    return f"{sec // 3600}h{(sec % 3600) // 60:02d}m"


def _track_line(it: dict) -> str:
    title = html.escape((it.get("title") or "?")[:70])
    st = it.get("status")
    t = it.get("torrent") or {}
    head = f"<b>#{it['idx'] + 1}</b> "
    if it.get("source"):
        head += f"🔐 <b><u>{html.escape(it['source'])}</u></b> · "
    if st == "sending":
        return head + f"⏳ <b>{title}</b>\n   <i>sending…</i>"
    if st == "queued":
        return head + f"▫️ {title}\n   <i>waiting…</i>"
    if st == "failed":
        return head + f"❌ <b>{title}</b>\n   <i>not added: {html.escape(_short_error(it.get('error') or ''))}</i>"
    if st == "removed":
        return head + f"🗑 <s>{title}</s>\n   <i>removed</i>"
    state = t.get("state") or ""
    pct = float(t.get("progress") or 0) * 100
    seeds, peers = t.get("num_seeds", 0), t.get("num_leechs", 0)
    dup = " <i>(already in qBit)</i>" if it.get("duplicate") else ""
    if _no_metadata(t):
        waited = time.time() - it.get("meta_since", time.time())
        icon = "⚠️" if st == "stuck" else "🧲"
        extra = []
        if it.get("rescued"):
            extra.append("extra trackers added")
        if st == "stuck":
            msg = f"no metadata after {_fmt_dur(waited)} — probably dead / no seeders"
        elif state.startswith("queued"):
            msg = f"queued in qBittorrent, no metadata yet · {_fmt_dur(waited)}"
        elif state.startswith("paused") or state.startswith("stopped"):
            msg = "paused before metadata arrived"
        else:
            msg = f"fetching metadata · {_fmt_dur(waited)}"
        return (head + f"{icon} <b>{title}</b>{dup}\n   {msg} · 🌱 {seeds} · 👥 {peers}"
                + (f" · <i>{', '.join(extra)}</i>" if extra else ""))
    if pct >= 100 or state in ("uploading", "stalledUP", "pausedUP", "stoppedUP", "queuedUP", "forcedUP"):
        return head + f"✅ <b>{title}</b>{dup}\n   complete"
    size = int(t.get("size") or t.get("total_size") or 0)
    dl = int(t.get("dlspeed") or 0)
    eta = int(t.get("eta") if t.get("eta") is not None else -1)
    eta_s = _fmt_dur(eta) if 0 < eta < 8640000 else "—"
    label = _QBIT_STATE_TEXT.get(state, state)
    icon = "⬇️" if state in ("downloading", "forcedDL") else ("🟡" if state.startswith("stalled")
                                                            or state.startswith("queued") else "📥")
    nfiles = it.get("nfiles")
    files = f" · 📄 {nfiles} file{'s' if nfiles != 1 else ''}" if nfiles else ""
    return (head + f"{icon} <b>{title}</b>{dup}\n   {pct:.1f}% of {_human_size(size)} · "
            f"⬇️ {_human_size(dl)}/s · ⏳ {eta_s} · 🌱 {seeds}{files} · <i>{html.escape(label)}</i>")


def _short_error(err: str) -> str:
    low = err.lower()
    if "can't reach" in low or "connection refused" in low or "fetch" in low and "not visible" in low:
        return "download link unreachable (from the bot and from qBittorrent)"
    if "no magnet or download link" in low:
        return "result has no magnet / link"
    return err[:160]


def _track_view(tag: str, trk: dict, final: str = "") -> tuple[str, InlineKeyboardMarkup]:
    items = trk["items"]
    ok = sum(1 for it in items if it.get("status") in ("ok", "stuck"))
    head = (f"📥 <b>Sending {len(items)} to qBittorrent</b>" if trk.get("phase") == "send"
            else f"📊 <b>Tracking {ok} download{'s' if ok != 1 else ''}</b>")
    if trk.get("seed_only"):
        lines = [head, f"<i>🌱 Offsite box only · category <code>{html.escape(trk['seed_only'])}</code></i>",
                 "<i>🌱 It seeds there for upload and is never copied to the Pi.</i>"]
    else:
        lines = [head, f"<i>📂 <code>{html.escape(trk.get('path') or '(default)')}</code>"
                       + (f" · category <code>{html.escape(QBIT_CATEGORY)}</code>" if QBIT_CATEGORY else "")
                       + "</i>"]
    if trk.get("seed_only"):
        pass
    elif any(it.get("client") == "offsite" for it in items) or (trk.get("phase") == "send"
                                                             and offsite_adds_on()):
        lines.append("<i>🌱 On the offsite box: it seeds there, and a copy comes home to the folder above.</i>")
    elif any(it.get("source") and it.get("status") in ("ok", "stuck") for it in items):
        lines.append("<i>🔐 Private indexer: keep it seeding in qBittorrent (hit-and-run rules).</i>")
    lines.append("")
    body = [_track_line(it) for it in items]
    if sum(len(x) for x in body) > 3000:
        # Many picks: one short line each so the message stays under Telegram's limit.
        body = [_track_line(it).split("\n")[0][:110] for it in items]
    lines += body
    if final:
        lines += ["", final]
    elif trk.get("phase") == "track":
        lines += ["", f"<i>🔴 live · updated {datetime.now().strftime('%H:%M:%S')}</i>"]
    rows = []
    for it in items:
        n = it["idx"] + 1
        if it.get("status") == "stuck":
            rows.append([InlineKeyboardButton(f"🗑 #{n} remove & pick another",
                                              callback_data=f"dl:r:{tag}:{it['idx']}")])
        elif it.get("status") == "failed":
            rows.append([InlineKeyboardButton(f"↩️ #{n} pick another",
                                              callback_data=f"dl:r:{tag}:{it['idx']}")])
    bottom = [InlineKeyboardButton("⬇️ Downloads", callback_data=f"dl:v:{tag}")]
    if trk.get("phase") != "send" and trk.get("media_type") in MEDIA_TYPES and not trk.get("seed_only") and \
            any(it.get("status") in ("ok", "stuck") and it.get("hash") for it in items):
        rows.append([InlineKeyboardButton(
            f"📂 Wrong folder — move to {_media_icon(_other_media(trk['media_type']))}s",
            callback_data=f"dl:M:{tag}")])
    if trk.get("phase") != "send":
        rows.append([InlineKeyboardButton("➕ Pick more from this search", callback_data=f"dl:a:{tag}")])
    if trk.get("phase") == "track" and not final:
        bottom.append(InlineKeyboardButton("⏹ Stop tracking", callback_data=f"dl:k2:{tag}"))
    rows.append(bottom)
    text = "\n".join(lines)
    if len(text) > 4000:
        text = text[:3990] + "\n…"
    return text, InlineKeyboardMarkup(rows)


async def _track_edit(context, entry: dict, tag: str, trk: dict, final: str = "") -> None:
    text, kb = _track_view(tag, trk, final)
    if text == trk.get("_last"):
        return
    try:
        await context.bot.edit_message_text(text, chat_id=trk["chat_id"], message_id=trk["message_id"],
                                            parse_mode="HTML", reply_markup=kb,
                                            disable_web_page_preview=True)
        trk["_last"] = text
    except RetryAfter as e:
        await asyncio.sleep(float(getattr(e, "retry_after", 3)) + 0.5)
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            print(f"[dl] tracker edit failed: {e}")
    except TelegramError as e:
        print(f"[dl] tracker edit failed: {e}")


def _client_for(it: dict) -> "QbitClient":
    """The qBittorrent a tracked item was sent to (the offsite box's or the Pi's)."""
    return _get_offsite_qbit() if it.get("client") == "offsite" or offsite_only() else _get_qbit()


def _poll_items(live: list[dict]) -> list[dict] | None:
    """Blocking. qBit rows for the tracked items, asking each qBittorrent for its own.
    None when a poll failed (so nothing is wrongly marked removed)."""
    rows: list[dict] = []
    by_client: dict[str, list[str]] = {}
    for it in live:
        by_client.setdefault(it.get("client") or "pi", []).append(it["hash"])
    for client, hashes in by_client.items():
        qb = _get_offsite_qbit() if client == "offsite" or offsite_only() else _get_qbit()
        try:
            rows += qb.info(hashes)
        except Exception as e:
            print(f"[dl] tracker poll failed ({client}): {e}")
            return None
    return rows


def _rescue_metadata(ih: str) -> None:
    qb = _get_qbit()
    try:
        qb.add_trackers(ih, EXTRA_TRACKERS)
    except Exception as e:
        print(f"[dl] addTrackers failed for {ih[:8]}: {e}")
    try:
        qb.reannounce([ih])
    except Exception as e:
        print(f"[dl] reannounce failed for {ih[:8]}: {e}")


def _batch_folders(entry: dict, picks: list[int]) -> str:
    """The folder(s) the picked results really go to, for the tracking message.
    Results can carry their own folder (/freeleech sends movies and shows apart)."""
    default = entry.get("save_path") or QBIT_SAVE_PATH
    folders = sorted({entry["results"][i].get("save_path") or default for i in picks} - {""})
    return " + ".join(folders) or default


def _batch_seed_category(entry: dict, picks: list[int]) -> str:
    """The offsite box category a batch only seeds in ("" when it's copied to the Pi).
    entry["seed_only"]: the answer to "copy to the Pi?" (None = not asked: Hunt seeds, the rest copy)."""
    results = entry["results"]
    hunt = next((results[i]["offsite_category"] for i in picks if results[i].get("offsite_category")), "")
    choice = entry.get("seed_only")
    if choice is None:
        return hunt
    return (hunt or DL_SEED_CATEGORY) if choice else ""


def copy_question_needed(entry: dict) -> bool:
    """Ask "copy to the Pi, or only seed?" before sending: only when downloads go to the offsite box."""
    return DL_ASK_COPY and offsite_adds_on()


def _copy_question_view(tag: str, entry: dict, picks: list[int]) -> tuple[str, InlineKeyboardMarkup]:
    results = entry.get("results", [])
    hunt = any(results[i].get("offsite_category") for i in picks)
    n = len(picks)
    what = "it" if n == 1 else f"these {n}"
    lines = [f"📥 <b>Copy {what} to the Pi?</b>", ""]
    folders = [_pick_folder(entry, i) for i in picks]
    same = len({kind for kind, _ in folders}) == 1
    for i, (kind, _) in list(zip(picks, folders))[:8]:
        lines.append(f"  • <b>#{i + 1}</b> {html.escape((results[i].get('title') or '?')[:70])}"
                     + ("" if same else f" → {_FOLDER_LABELS[kind]}"))
    if n > 8:
        lines.append(f"  <i>… and {n - 8} more</i>")
    if same:
        kind, why = folders[0]
        lines.append(f"📂 Goes to: <b>{_FOLDER_LABELS[kind]}</b>" + (f" <i>({html.escape(why)})</i>" if why else ""))
    lines += ["",
              "📥 <b>Copy to the Pi</b>: the offsite box downloads it, seeds it, and a copy comes home "
              "for Plex and Jellyfin.",
              "🌱 <b>Seed only</b>: it stays on the offsite box just to seed (upload ratio) and is never "
              "copied to the Pi. It leaves the offsite box by the usual clean-up rules."]
    copy = InlineKeyboardButton("📥 Copy to the Pi", callback_data=f"dl:w:{tag}:pi")
    seed = InlineKeyboardButton("🌱 Seed only", callback_data=f"dl:w:{tag}:seed")
    first = [seed, copy] if hunt else [copy, seed]      # 🏹 Hunt is for upload: seed only first
    rows = [first]
    kinds = {kind for kind, _ in folders}
    if "audiobook" not in kinds:
        one, many = {"movie": "🎬 Movie", "show": "📺 Show"}, {"movie": "🎬 Movies", "show": "📺 Shows"}
        row = []
        for kind in ("movie", "show"):
            if kinds == {kind}:
                continue                       # already goes there
            if len(kinds) > 1 or "other" in kinds:
                label = f"📂 {'Put it' if n == 1 else 'Put all'} in {many[kind]}"
            else:
                label = f"🔄 Wrong, it's a {one[kind]}" if n == 1 else f"🔄 Wrong, they're {many[kind]}"
            row.append(InlineKeyboardButton(label, callback_data=f"dl:w:{tag}:{kind}"))
        rows.append(row)
    rows.append([InlineKeyboardButton("↩️ Back to the list", callback_data=f"dl:w:{tag}:back")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


# "S01", "S01E02" or "Season 1" in a torrent's name. Stricter than _episode_group: S1m0ne is a movie.
_SEASON_TAG_RE = re.compile(r"\bs\d{2}(?:[\s._-]*e\d{1,3})?(?![0-9a-z])|\bseason[\s._-]*\d{1,2}(?![0-9a-z])", re.IGNORECASE)


_FOLDER_LABELS = {"movie": "🎬 Movies", "show": "📺 Shows", "audiobook": "🎧 Audiobooks", "other": "📁 Other"}


def _pick_folder(entry: dict, i: int) -> tuple[str, str]:
    """Where one result goes ("movie" | "show" | "audiobook" | "other") and why. In order: the folder
    you tapped on the question or the result's own one, then a season or episode in its name (the bot
    can take a show for a movie: TVmaze has Arcane as "Arcane: League of Legends"), then the search's
    type. A movie you chose yourself stays a movie."""
    r = entry["results"][i]
    own = r.get("save_path")
    if own:
        kind = {QBIT_MOVIES_PATH: "movie", QBIT_SHOWS_PATH: "show", QBIT_AUDIOBOOKS_PATH: "audiobook"}.get(own, "other")
        return kind, r.get("folder_why") or ""
    media, why = entry.get("media_type"), entry.get("detected") or ""
    if media == "movie" and why not in ("", "you switched it", "you picked it") \
            and _SEASON_TAG_RE.search(r.get("title") or ""):
        return "show", _WHY_SEASON
    return (media if media in _FOLDER_LABELS else "other"), why


_WHY_SEASON = "season or episode in the name"


def _set_pick_folder(entry: dict, picks: list[int], kind: str) -> None:
    """🔄 on the question: these results go to Movies / Shows, whatever the bot guessed."""
    for i in picks:
        entry["results"][i].update(save_path=_save_path_for_media(kind), folder_why="you switched it")


def _apply_folders(entry: dict, picks: list[int]) -> None:
    """Just before sending: fix the folder each pick was shown with. When they all go to the other folder
    than the search's, the search switches too, so "Wrong folder" afterwards offers the right one."""
    folders = [_pick_folder(entry, i) for i in picks]
    kinds = {kind for kind, _ in folders}
    media = entry.get("media_type")
    if media not in MEDIA_TYPES or not kinds <= set(MEDIA_TYPES):
        return
    if len(kinds) == 1 and media not in kinds:
        entry.update(media_type=folders[0][0], save_path=_save_path_for_media(folders[0][0]),
                     detected=folders[0][1])
        return
    for i, (kind, why) in zip(picks, folders):
        if kind != media and not entry["results"][i].get("save_path"):
            entry["results"][i].update(save_path=_save_path_for_media(kind), folder_why=why)


async def _send_batch(context, tag: str, entry: dict, picks: list[int]) -> None:
    _apply_folders(entry, picks)
    results = entry["results"]
    save_path = entry.get("save_path") or QBIT_SAVE_PATH
    trk = {"items": [{"idx": i, "title": results[i].get("title") or "?", "status": "queued",
                      "source": source_name(results[i])}
                     for i in picks],
           "phase": "send", "chat_id": entry["chat_id"], "message_id": entry["message_id"],
           "path": _batch_folders(entry, picks), "media_type": entry.get("media_type"),
           # seed-only grabs (🏹 Hunt, or "Seed only" picked): never copied to the Pi
           "seed_only": _batch_seed_category(entry, picks)}
    entry["tracking"] = trk
    try:
        await _track_edit(context, entry, tag, trk)
        for it in trk["items"]:
            it["status"] = "sending"
            await _track_edit(context, entry, tag, trk)
            try:
                r = results[it["idx"]]
                res = await qbit_add_verified_async(r, save_path=r.get("save_path") or save_path,
                                                    seed_only=entry.get("seed_only"))
            except Exception as e:
                print(f"[qbit] add failed: {e!r}")
                res = {"ok": False, "error": str(e)}
            if res.get("ok"):
                entry.setdefault("sent", []).append(it["idx"])
                it.update(status="ok", hash=res.get("hash") or "", torrent=res.get("torrent") or {},
                          duplicate=res.get("duplicate"), method=res.get("method"),
                          client=res.get("client") or "pi")
            else:
                it.update(status="failed", error=res.get("error") or "unknown error")
            print(f"[dl] batch {tag}: {it['title'][:60]!r} → {it['status']} "
                  f"({res.get('method') or res.get('error')})")
        entry["selected"] = []
        entry["sending"] = False
        _fire_show_hooks(context, entry, trk)
        if ON_BATCH_SENT and any(it["status"] == "ok" for it in trk["items"]):
            for hook in ON_BATCH_SENT:
                try:
                    await hook(context, entry, trk)
                except Exception as e:  # noqa: BLE001 — a hook must never break sending
                    print(f"[dl] batch-sent hook failed: {e!r}")
        await _track_loop(context, tag, entry, trk)
    except Exception as e:
        print(f"[dl] batch crashed: {e!r}")
        _report_bg("/dl send + tracker", e, context)
        entry["sending"] = False
        await _track_edit(context, entry, tag, trk, final=f"⚠️ Tracking stopped: {html.escape(repr(e))}")


def _picked_quality(entry: dict, trk: dict) -> str:
    """Follow at the resolution the user actually downloaded."""
    if entry.get("quality") not in (None, "", "any"):
        return entry["quality"]
    for it in trk["items"]:
        if it["status"] == "ok":
            res = mp.parse(it.get("title") or "")["res"]
            if res:
                return {2160: "2160p", 1080: "1080p", 720: "720p"}.get(res, "1080p")
    return _profile_quality()


def switch_media_type(entry: dict) -> tuple[str, int, str]:
    """Blocking. Flip movie<->show for a result list: new save path for
    anything picked from now on, and MOVE torrents already sent from it
    (files included) to the other folder. Returns (new_type, moved, error)."""
    new = _other_media(entry.get("media_type"))
    path = _save_path_for_media(new)
    entry["media_type"], entry["save_path"] = new, path
    entry["detected"] = "you switched it"
    for r in entry.get("results") or []:      # folders set for single results: this switch is newer
        if r.pop("folder_why", None):
            r.pop("save_path", None)
    trk = entry.get("tracking") or {}
    sent = [it for it in trk.get("items", []) if it.get("status") in ("ok", "stuck") and it.get("hash")]
    there = [it["hash"] for it in sent if it.get("client") == "offsite" or offsite_only()]
    hashes = [it["hash"] for it in sent if it["hash"] not in there]
    if trk:
        trk["path"], trk["media_type"] = path, new
    moved, errors = 0, []
    if trk and not trk.get("seed_only"):
        # the offsite box's category decides where the sync puts the copy; once it's copied, that's settled
        gone = [it["hash"] for it in trk.get("items", []) if it.get("status") == "removed" and it.get("hash")]
        home = [h for h in there + gone if offsite_local_path(h)]
        todo = [h for h in there if h not in home]
        if todo:
            try:
                _set_offsite_category(todo, _offsite_category(path))
                moved += len(todo)
            except Exception as e:  # noqa: BLE001 — shown to the user
                errors.append(str(e))
        if home:
            errors.append(f"{len(home)} already copied to the Pi, so the files must be moved there")
    if hashes:
        try:
            _get_qbit().set_location(hashes, path)
            moved += len(hashes)
        except Exception as e:
            errors.append(str(e))
    return new, moved, "; ".join(errors)


def _set_offsite_category(hashes: list[str], cat: str) -> None:
    """Blocking. qBittorrent refuses a category it doesn't have, so it's made first."""
    qb = _get_offsite_qbit()
    try:
        qb._call("/api/v2/torrents/createCategory", {"category": cat, "savePath": ""})
    except Exception:  # noqa: BLE001 — it exists already (HTTP 409)
        pass
    qb._call("/api/v2/torrents/setCategory", {"hashes": "|".join(hashes), "category": cat})
    _offsite_changed()


def _fire_show_hooks(context, entry: dict, trk: dict) -> None:
    if entry.get("media_type") != "show" or not any(it["status"] == "ok" for it in trk["items"]):
        return
    if trk.get("seed_only"):
        return            # only seeds on the offsite box: it never reaches the library, nothing to follow
    info = {
        "title": entry.get("show_title") or (entry.get("parsed") or {}).get("title") or "",
        "tvmaze_id": entry.get("tvmaze_id"),
        "quality": _picked_quality(entry, trk),
        "season": (entry.get("parsed") or {}).get("season"),
    }
    chat_id = trk["chat_id"]

    async def _run():
        for hook in ON_SHOW_DOWNLOADED:
            try:
                await hook(context, chat_id, info)
            except Exception as e:
                print(f"[dl] show-downloaded hook failed: {e!r}")
    context.application.create_task(_run())


async def _track_loop(context, tag: str, entry: dict, trk: dict) -> None:
    trk["phase"] = "track"
    started = time.time()
    while True:
        live = [it for it in trk["items"] if it["status"] in ("ok", "stuck") and it.get("hash")]
        if live:
            rows = await asyncio.to_thread(_poll_items, live)
            if rows is not None:
                by_hash = {r.get("hash"): r for r in rows}
                for it in live:
                    t = by_hash.get(it["hash"])
                    if t is None:
                        # one empty answer can be a qBit hiccup — need 2 in a row
                        it["miss"] = it.get("miss", 0) + 1
                        if it["miss"] >= 2:
                            it.update(status="removed")
                        continue
                    it["miss"] = 0
                    it["torrent"] = t
                    qb = _client_for(it)
                    if _no_metadata(t):
                        it.setdefault("meta_since", min(time.time(), int(t.get("added_on") or time.time())))
                        waited = time.time() - it["meta_since"]
                        private = bool((entry.get("results") or [{}] * (it["idx"] + 1))[it["idx"]].get("private"))
                        if waited >= DL_META_RESCUE_SECONDS and not it.get("rescued") and EXTRA_TRACKERS \
                                and not private and it.get("client") != "offsite":
                            it["rescued"] = True
                            await asyncio.to_thread(_rescue_metadata, it["hash"])
                        if waited >= DL_META_STUCK_SECONDS:
                            it["status"] = "stuck"
                    else:
                        if it["status"] == "stuck":
                            it["status"] = "ok"
                        if "nfiles" not in it:
                            try:
                                it["nfiles"] = len(await asyncio.to_thread(qb.files, it["hash"]))
                            except Exception:
                                it["nfiles"] = 0
        active = [it for it in trk["items"] if it["status"] in ("ok", "stuck")]
        waiting_meta = [it for it in active if _no_metadata(it.get("torrent") or {})
                        and it["status"] == "ok"]
        stuck = [it for it in active if it["status"] == "stuck"]
        failed = [it for it in trk["items"] if it["status"] == "failed"]
        final = ""
        if trk.get("stop"):
            final = "⏹ Tracking stopped — /downloads for live progress."
        elif not active and not failed:
            final = "🗑 Nothing left to track."
        elif not waiting_meta and not stuck:
            n = len(active)
            final = (f"✅ <b>{n} download{'s' if n != 1 else ''} running</b> — all have metadata. "
                     "/downloads for live progress." if n else "")
            if failed:
                final += ("\n" if final else "") + f"❌ {len(failed)} could not be added (see above)."
        elif time.time() - started >= DL_TRACK_MAX_SECONDS:
            final = "⏱ Stopped watching after 10 min — /downloads for live progress."
        if final:
            if stuck:
                final += ("\n⚠️ Stuck ones stay in qBittorrent until you remove them "
                          "(button below) — they may still start if a seeder shows up.")
            trk["phase"] = "done"
            await _track_edit(context, entry, tag, trk, final=final)
            return
        await _track_edit(context, entry, tag, trk)
        await asyncio.sleep(DL_TRACK_INTERVAL)


async def on_dl_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await _safe_answer(query)
    data = query.data or ""
    parts = data.split(":")
    # forms:
    #   dl:m:<flow_id>:movie|show  — choose media type
    #   dl:q:<flow_id>:quality      — choose quality (1080p/720p/2160p/any)
    #   dl:c:<flow_id>              — cancel pre-search wizard
    #   dl:p:<tag>:<idx>            — (old messages) send just result idx
    #   dl:b:<tag>:<idx> / dl:z:<tag> — toggle one result / clear the selection
    #   dl:d:<tag>                  — send every selected result, then live-track them
    #   dl:w:<tag>:pi|seed|back     — offsite box on: copy them to the Pi, or only seed (asked after dl:d)
    #   dl:r:<tag>:<idx>            — remove a stuck torrent + back to the results
    #   dl:v:<tag> / dl:k2:<tag>    — open /downloads / stop the live tracker
    #   dl:x:<tag>                  — cancel result selection
    #   dl:g:<tag>:<page>           — goto page (pagination Next/Prev)
    #   dl:y:<tag>:<year>           — disambiguation: filter by year (0 = show all)
    #   dl:s:<flow_id>:<n>          — season picker (0 = complete, -1 = none)
    #   dl:t:<flow_id>:<tvmaze_id>  — pick between same-name shows
    #   dl:n:<sid> / dl:k:<sid>     — running search: show results now / cancel
    #   dl:S:<tag>:px|all          — 🔐 PrivIndex only / 🌐 All trackers

    flows = context.user_data.setdefault(DL_FLOW_KEY, {})

    if len(parts) >= 3 and parts[1] == "c":
        flow_id = parts[2]
        flows.pop(flow_id, None)
        await _safe_edit(query, "❌ Cancelled.")
        return

    if len(parts) >= 4 and parts[1] == "m":
        flow_id = parts[2]
        media = parts[3].lower()
        flow = flows.get(flow_id)
        if not flow:
            await _safe_edit(query, "⚠️ This setup expired. Run /dl again.")
            return
        if media not in MEDIA_TYPES:
            await _safe_edit(query, "⚠️ Invalid media type.")
            return
        if flow.get("media_type") != media:
            # switching from the season picker: forget show-only state
            for k in ("show_id", "show_label", "show_choices", "catchup", "airing"):
                flow.pop(k, None)
            flow["season"] = None
            flow["season_asked"] = media == "movie"
        flow["media_type"] = media
        flow["detected"] = "you picked it"
        await _advance_flow(query.message, context, flow_id, flow)
        return

    if len(parts) >= 4 and parts[1] == "q":
        flow_id = parts[2]
        quality = parts[3].lower()
        flow = flows.get(flow_id)
        if not flow:
            await _safe_edit(query, "⚠️ This setup expired. Run /dl again.")
            return
        if quality not in QUALITY_ORDER:
            await _safe_edit(query, "⚠️ Invalid quality.")
            return
        flow["quality"] = quality
        await _advance_flow(query.message, context, flow_id, flow)
        return

    # dl:s:<flow_id>:<n>  — season picked (0 = complete series, -1 = no season)
    if len(parts) >= 4 and parts[1] == "s":
        flow_id = parts[2]
        flow = flows.get(flow_id)
        if not flow:
            await _safe_edit(query, "⚠️ This setup expired. Run /dl again.")
            return
        try:
            season = int(parts[3])
        except ValueError:
            await _safe_edit(query, "⚠️ Invalid season.")
            return
        if season == -2:
            flow["catchup"] = True
        flow["season"] = season if season >= 0 else None
        flow["season_asked"] = True
        await _advance_flow(query.message, context, flow_id, flow)
        return

    # dl:t:<flow_id>:<tvmaze_id>  — disambiguated between same-name shows
    if len(parts) >= 4 and parts[1] == "t":
        flow_id = parts[2]
        flow = flows.get(flow_id)
        if not flow:
            await _safe_edit(query, "⚠️ This setup expired. Run /dl again.")
            return
        try:
            flow["show_id"] = int(parts[3])
        except ValueError:
            await _safe_edit(query, "⚠️ Invalid show.")
            return
        flow["show_label"] = (flow.get("show_choices") or {}).get(parts[3]) or flow.get("show_label")
        await _ask_season(query.message, flow_id, flow)
        return

    # dl:n:<sid> show results now / dl:k:<sid> cancel — act on a running search
    if len(parts) >= 3 and parts[1] in ("n", "k"):
        ctl = ACTIVE_SEARCHES.get(parts[2])
        if not ctl:
            return  # search already finished; its final message is on the way
        ctl["action"] = "now" if parts[1] == "n" else "cancel"
        ctl["event"].set()
        return

    pending = context.user_data.get(PENDING_KEY, {})

    if len(parts) >= 3 and parts[1] == "x":
        tag = parts[2]
        pending.pop(tag, None)
        await _safe_edit(query, "❌ Cancelled.")
        return

    if len(parts) >= 4 and parts[1] == "g":
        tag = parts[2]
        try:
            page = int(parts[3])
        except ValueError:
            await _safe_edit(query, "⚠️ Invalid page.")
            return

        entry = pending.get(tag)
        if not entry:
            await _safe_edit(query, "⚠️ This selection expired. Run /dl again.")
            return

        # Re-render from the already-fetched result set — no new Jackett
        # search needed, so paging is instant even on a slow Pi/indexer.
        entry["page"] = page
        text, kb = _build_results_view(tag, entry)
        await _safe_edit(query, text, parse_mode="HTML", reply_markup=kb,
                          disable_web_page_preview=True)
        return

    if len(parts) >= 4 and parts[1] == "y":
        tag = parts[2]
        try:
            year_choice = int(parts[3])
        except ValueError:
            await _safe_edit(query, "⚠️ Invalid choice.")
            return

        entry = pending.get(tag)
        if not entry:
            await _safe_edit(query, "⚠️ This selection expired. Run /dl again.")
            return

        full_results = entry.get("full_results", entry.get("results", []))
        if year_choice == 0:
            # "Show all" — keep the full unfiltered result set.
            entry["results"] = full_results
        else:
            year_pattern = re.compile(rf"\b{year_choice}\b")
            filtered = [
                r for r in full_results
                if year_pattern.search(r.get("title") or "")
            ]
            # Shouldn't normally happen (the year came from these same
            # results), but fall back to the full set rather than showing
            # an empty page.
            entry["results"] = filtered or full_results
        entry["page"] = 0

        text, kb = _build_results_view(tag, entry)
        await _safe_edit(query, text, parse_mode="HTML", reply_markup=kb,
                          disable_web_page_preview=True)
        return

    # dl:S:<tag>:px|fl|all — 🔐 PrivIndex only / 🆓 Freeleech only / 🌐 All trackers
    if len(parts) >= 4 and parts[1] == "S":
        entry = pending.get(parts[2])
        if not entry:
            await _safe_edit(query, "⚠️ This selection expired. Run /dl again.")
            return
        entry["src"] = parts[3] if parts[3] in ("px", "fl") else ""
        entry["page"] = 0
        text, kb = _build_results_view(parts[2], entry)
        await _safe_edit(query, text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
        return

    # dl:F:<tag>:q|a open filter · dl:f:<tag>:q|a:<key|*> toggle · dl:O / dl:o:<tag>:<mode> sort
    if len(parts) >= 4 and parts[1] in ("F", "f", "o") or (len(parts) >= 3 and parts[1] == "O"):
        entry = pending.get(parts[2])
        if not entry:
            await _safe_edit(query, "⚠️ This selection expired. Run /dl again.")
            return
        if parts[1] == "F" and parts[3] in ("q", "a"):
            text, kb = _filter_view(parts[2], entry, parts[3])
        elif parts[1] == "f" and len(parts) >= 5 and parts[3] in ("q", "a"):
            field = "qf" if parts[3] == "q" else "af"
            cur = list(entry.get(field) or [])
            if parts[4] == "*":
                cur = []
            elif parts[4] in cur:
                cur.remove(parts[4])
            else:
                cur.append(parts[4])
            entry[field] = cur
            entry["page"] = 0
            text, kb = _filter_view(parts[2], entry, parts[3])
        elif parts[1] == "O":
            text, kb = _sort_view(parts[2], entry)
        elif parts[1] == "o" and parts[3] in dict(SORT_MODES):
            entry["sort"] = parts[3]
            entry["page"] = 0
            text, kb = _build_results_view(parts[2], entry)
        else:
            return
        await _safe_edit(query, text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
        return

    # dl:M:<tag> — wrong movie/show guess: switch + move what was already sent
    if len(parts) >= 3 and parts[1] == "M":
        entry = pending.get(parts[2])
        if not entry:
            await _safe_edit(query, "⚠️ This selection expired — use /downloads → 📂 Move.")
            return
        new, moved, err = await asyncio.to_thread(switch_media_type, entry)
        note = f"🔄 Now treated as a <b>{_media_icon(new)}</b> → <code>{html.escape(entry['save_path'])}</code>"
        if moved:
            note += f"\n📂 Moved {moved} torrent(s) already sent there (files included)."
        if err:
            note += f"\n⚠️ Couldn't move the ones already sent: <code>{html.escape(err[:150])}</code>"
        trk = entry.get("tracking")
        if trk and trk.get("phase") in ("track", "done") and query.message.message_id == trk.get("message_id"):
            trk.pop("_last", None)
            await _track_edit(context, entry, parts[2], trk)
            await query.message.reply_text(note, parse_mode="HTML")
        else:
            entry["notes"] = [n for n in (entry.get("notes") or []) if not n.startswith("Switched")] + \
                [f"Switched to {new} — downloads go to {entry['save_path']}"]
            await _rerender_results(context, parts[2], entry, fallback_chat=query.message.chat)
            if moved or err:
                await query.message.reply_text(note, parse_mode="HTML")
        print(f"[dl] {parts[2]}: switched to {new}, moved {moved} ({err or 'ok'})")
        return

    # dl:b:<tag>:<idx> toggle (fallback buttons) · dl:z:<tag> clear selection
    if len(parts) >= 4 and parts[1] == "b":
        entry = pending.get(parts[2])
        if not entry:
            await _safe_edit(query, "⚠️ This selection expired. Run /dl again.")
            return
        try:
            idx = int(parts[3])
        except ValueError:
            return
        if 0 <= idx < len(entry.get("results", [])) and not entry.get("sending"):
            _toggle_selected(entry, idx)
            await _rerender_results(context, parts[2], entry, fallback_chat=query.message.chat)
        return

    if len(parts) >= 3 and parts[1] == "z":
        entry = pending.get(parts[2])
        if entry and not entry.get("sending"):
            entry["selected"] = []
            await _rerender_results(context, parts[2], entry, fallback_chat=query.message.chat)
        return

    # dl:d:<tag> download everything selected · dl:p:<tag>:<idx> (old
    # messages) download just that one
    if (len(parts) >= 3 and parts[1] == "d") or (len(parts) >= 4 and parts[1] == "p"):
        tag = parts[2]
        entry = pending.get(tag)
        if not entry:
            await _safe_edit(query, "⚠️ This selection expired. Run /dl again.")
            return
        if entry.get("sending"):
            return
        results = entry.get("results", [])
        if parts[1] == "p":
            try:
                picks = [int(parts[3])]
            except ValueError:
                picks = []
        else:
            picks = list(entry.get("selected") or [])
        picks = [i for i in picks if 0 <= i < len(results)]
        if not picks:
            await _rerender_results(context, tag, entry, fallback_chat=query.message.chat)
            return
        if not downloads_ready():
            links = "\n\n".join(
                f"<b>{html.escape((results[i].get('title') or '?')[:90])}</b>\n"
                f"<code>{html.escape((results[i].get('magnet') or results[i].get('link') or '')[:400])}</code>"
                for i in picks)
            await _safe_edit(query, "ℹ️ qBittorrent not configured — here are the links:\n\n" + links,
                             parse_mode="HTML", disable_web_page_preview=True)
            return
        entry["chat_id"], entry["message_id"] = query.message.chat_id, query.message.message_id
        if copy_question_needed(entry):
            # One more question first: copy to the Pi, or only seed on the offsite box (dl:w)
            entry["ask_picks"] = picks
            text, kb = _copy_question_view(tag, entry, picks)
            await _safe_edit(query, text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
            return
        entry["seed_only"] = None
        entry["sending"] = True
        context.application.create_task(_send_batch(context, tag, entry, picks))
        return

    # dl:w:<tag>:pi|seed|back  the answer to "copy to the Pi, or only seed?"; :movie|show changes the folder
    if len(parts) >= 4 and parts[1] == "w":
        tag = parts[2]
        entry = pending.get(tag)
        if not entry:
            await _safe_edit(query, "⚠️ This selection expired. Run /dl again.")
            return
        if entry.get("sending"):
            return
        if parts[3] in MEDIA_TYPES and entry.get("ask_picks"):
            _set_pick_folder(entry, entry["ask_picks"], parts[3])
            text, kb = _copy_question_view(tag, entry, entry["ask_picks"])
            await _safe_edit(query, text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
            return
        picks = [i for i in entry.pop("ask_picks", None) or []
                 if 0 <= i < len(entry.get("results", []))]
        if parts[3] == "back" or not picks:
            await _rerender_results(context, tag, entry, fallback_chat=query.message.chat)
            return
        entry["chat_id"], entry["message_id"] = query.message.chat_id, query.message.message_id
        entry["seed_only"] = parts[3] == "seed"
        entry["sending"] = True
        context.application.create_task(_send_batch(context, tag, entry, picks))
        return

    # dl:r:<tag>:<idx> remove a stuck torrent and go back to the results
    if len(parts) >= 4 and parts[1] == "r":
        tag = parts[2]
        entry = pending.get(tag)
        trk = (entry or {}).get("tracking") or {}
        try:
            idx = int(parts[3])
        except ValueError:
            return
        item = next((it for it in trk.get("items", []) if it["idx"] == idx), None)
        if not entry or not item:
            await query.message.reply_text("⚠️ That download list expired — use /downloads.")
            return
        if item.get("hash"):
            try:
                await asyncio.to_thread(_client_for(item).delete, [item["hash"]], True)
            except Exception as e:
                await query.message.reply_text(f"⚠️ Couldn't remove it from qBittorrent: {e}")
                return
        was_failed = item["status"] == "failed"
        if not was_failed:
            item["status"] = "removed"
            if idx in (entry.get("sent") or []):
                entry["sent"].remove(idx)
        entry["selected"] = []
        # New results message so the tracker message keeps tracking the rest.
        text, kb = _build_results_view(tag, entry)
        verb = "Skipped" if was_failed else "🗑 Removed"
        sent = await query.message.reply_text(
            f"{verb} <b>{html.escape((item.get('title') or '')[:80])}</b> — pick another:\n\n" + text,
            parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
        entry["chat_id"], entry["message_id"] = sent.chat_id, sent.message_id
        return

    # dl:a:<tag> re-open the same results in a new message (tracker keeps running)
    if len(parts) >= 3 and parts[1] == "a":
        entry = pending.get(parts[2])
        if not entry:
            await query.message.reply_text("⚠️ Those results expired — run /dl again.")
            return
        entry["selected"] = []
        text, kb = _build_results_view(parts[2], entry)
        sent = await query.message.reply_text(text, parse_mode="HTML", reply_markup=kb,
                                              disable_web_page_preview=True)
        entry["chat_id"], entry["message_id"] = sent.chat_id, sent.message_id
        return

    # dl:v:<tag> open /downloads in a NEW message (the tracker keeps its own)
    if len(parts) >= 3 and parts[1] == "v":
        try:
            import downloads_view as dview
            await dview.send_downloads(query.message, context)
        except Exception as e:
            await query.message.reply_text(f"⚠️ {e}")
        return

    if len(parts) >= 3 and parts[1] == "k2":
        entry = pending.get(parts[2])
        if entry and entry.get("tracking"):
            entry["tracking"]["stop"] = True
        return

    # Unknown dl: payload — ignore quietly
    return


# =============================================================
# 🧪 /trtest — verify Jackett + qBittorrent wiring
# =============================================================
async def trtest_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Wiring self-test: Jackett key, which indexers are really configured,
    a live per-indexer test search (status, result count, response time),
    TVmaze, and qBittorrent — with a concrete hint for every problem."""
    msg = await update.message.reply_text("🧪 Running torrent wiring test…")
    lines = ["🧪 <b>Torrent wiring test</b>",
             f"<i>build {html.escape(TORRENT2_BUILD_TAG)}</i>", ""]
    hints: list[str] = []

    # --- Jackett ---
    lines.append(f"<b>Jackett</b> · <code>{html.escape(JACKETT_HOST)}</code>")
    if not JACKETT_API_KEY:
        lines.append("   ❌ JACKETT_API_KEY is empty")
        hints.append("Set JACKETT_API_KEY (Jackett UI → top-right).")
    else:
        ok, ping_msg = await asyncio.to_thread(jackett_ping)
        lines.append(f"   {'✅' if ok else '❌'} {html.escape(ping_msg)}")
        if ok:
            ids = await asyncio.to_thread(refresh_configured_indexers, True)
            titles = _configured_cache["titles"]
            if ids is not None:
                lines.append(f"   📚 {len(ids)} indexer(s) configured in Jackett")
            wanted = configured_chain()
            missing = [i for i in wanted if i != "all" and ids is not None and i not in ids]

            await _edit_msg(msg, "\n".join(lines) + "\n\n<i>⏳ test-searching each indexer…</i>",
                            parse_mode="HTML")
            search = JackettSearch(["ubuntu"])
            search.indexers = [i for i in wanted if i not in missing] or ["all"]
            search.status = {i: "pending" for i in search.indexers}
            search.counts = {i: 0 for i in search.indexers}
            search._remaining = {i: 1 for i in search.indexers}
            search.start()
            await search.wait(SEARCH_TIMEOUT + 5)
            search.stop()

            lines.append("")
            lines.append("<b>Indexers</b> <i>(test search: ubuntu)</i>")
            shown = wanted + [i for i in search.indexers if i not in wanted]
            for ind in shown:
                label = html.escape(titles.get(ind, ind) if ind != "all" else "all (fallback)")
                if ind in missing:
                    lines.append(f"   🚫 <b>{label}</b> — not configured in Jackett (skipped)")
                    continue
                st = search.status.get(ind, "pending")
                secs = search.timings.get(ind)
                t_txt = f" · {secs:.1f}s" if secs is not None else ""
                if st == "ok":
                    slow = " 🐢" if secs and secs > 20 else ""
                    lines.append(f"   ✅ <b>{label}</b> — {search.counts[ind]} result(s){t_txt}{slow}")
                elif st == "empty":
                    lines.append(f"   ➖ <b>{label}</b> — answered, 0 matching{t_txt}")
                elif st == "pending":
                    lines.append(f"   ⏳ <b>{label}</b> — no answer within {SEARCH_TIMEOUT}s")
                else:
                    err = search.errors.get(ind, "error")
                    lines.append(f"   ⚠️ <b>{label}</b> — {html.escape(err[:80])}{t_txt}")
                    if "cloudflare" in err.lower() or "403" in err:
                        hints.append(f"{ind}: blocked by Cloudflare — set FlareSolverr in Jackett.")
            if missing:
                usable = sorted(ids or [])[:8]
                hints.append("Remove or add these in Jackett: " + ", ".join(missing)
                             + (". Configured IDs: " + ", ".join(usable) if usable else ""))
            working = [i for i in search.indexers if search.status.get(i) == "ok"]
            if not working:
                hints.append("No indexer returned results — open Jackett and use its "
                             "'Test' button on each indexer.")

    lines.append("")

    # --- TVmaze ---
    try:
        shows = await asyncio.to_thread(tvmaze_find_shows, "ted lasso")
        lines.append(f"<b>TVmaze</b> {'✅ reachable' if shows else '⚠️ no data'} "
                     "<i>(season lookup / follow)</i>")
    except Exception as e:
        lines.append(f"<b>TVmaze</b> ⚠️ {html.escape(str(e)[:80])} — season picker will be manual")
    lines.append("")

    # --- qBittorrent (offsite box only: there is none on the Pi, the offsite box part below covers it) ---
    if offsite_only():
        pass
    elif not qbit_is_configured():
        lines.append(f"<b>qBittorrent</b> · <code>{html.escape(QBIT_URL)}</code>")
        lines.append("   ❌ QBIT_URL / QBIT_USER / QBIT_PASS not all set")
        hints.append("Set QBIT_USER and QBIT_PASS.")
    else:
        lines.append(f"<b>qBittorrent</b> · <code>{html.escape(QBIT_URL)}</code>")
        try:
            ver = await qbit_version_async()
            lines.append(f"   ✅ Login OK — v<code>{html.escape(ver)}</code>")
            lines.append(f"   📂 movies <code>{html.escape(QBIT_MOVIES_PATH)}</code> · "
                         f"shows <code>{html.escape(QBIT_SHOWS_PATH)}</code>")
            if QBIT_CATEGORY:
                lines.append(f"   🏷 category <code>{html.escape(QBIT_CATEGORY)}</code>")
        except QbitError as e:
            lines.append(f"   ❌ {html.escape(str(e))}")
            hints.append("Check QBIT_URL is reachable from the bot and the WebUI credentials.")
        except Exception as e:
            lines.append(f"   ❌ Unexpected: <code>{html.escape(repr(e))}</code>")

    # --- Offsite box (scripts/offsite: downloads there, copies to the Pi) ---
    sb_lines, sb_hints = await asyncio.to_thread(_offsite_check)
    if sb_lines:
        if lines[-1]:
            lines.append("")
        lines.extend(sb_lines)
        hints.extend(sb_hints)

    if hints:
        lines.append("")
        lines.append("<b>💡 What to fix</b>")
        lines.extend(f"• {html.escape(h)}" for h in dict.fromkeys(hints))
    else:
        lines.append("")
        lines.append("🎉 <b>All good.</b>")

    await _edit_msg(msg, "\n".join(lines), parse_mode="HTML", disable_web_page_preview=True)


def _offsite_check() -> tuple[list[str], list[str]]:
    """/trtest's offsite box part: the same checks as `offsite_sync.py --check`.
    Nothing (no section) when the offsite box sync isn't set up on this machine."""
    import importlib.util
    if not features.on("offsite"):
        return ["<b>Offsite box</b> ➖ switched off in /features"], []
    here = os.path.dirname(os.path.abspath(__file__))
    script = os.path.join(here, "..", "offsite", "offsite_sync.py")
    env = os.path.join(here, "..", "offsite", "offsite.env")
    if not os.path.exists(script):
        return [], []
    if not os.path.exists(env):
        return ["<b>Offsite box</b> ➖ not set up <i>(scripts/offsite/offsite.env)</i>"], []
    try:
        spec = importlib.util.spec_from_file_location("offsite_sync", script)
        sb = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sb)
        cfg = sb.Config(env)
        if cfg.missing():
            return ([f"<b>Offsite box</b> ❌ missing in offsite.env: {html.escape(', '.join(cfg.missing()))}"],
                    ["Fill in scripts/offsite/offsite.env (template offsite.env.example)."])
        out = [f"<b>Offsite box</b> · <code>{html.escape(cfg.ssh_host)}</code>"]
        hints = []
        for ok, what, detail in sb.connectivity(cfg):
            icon = "✅" if ok else ("❌" if ok is False else "ℹ️")
            out.append(f"   {icon} {html.escape(what)}: {html.escape(detail)}")
            if ok is False:
                hints.append({"qBittorrent": "Offsite box qBittorrent: check OFFSITE_QBIT_URL / user / password "
                                             "(the offsite box's control panel).",
                              "SSH": "Offsite box SSH: is the key on the offsite box? ssh-copy-id -i "
                                     "~/.ssh/offsite_ed25519.pub <user>@<host>",
                              "copy tool": "Install rclone on the Pi: sudo apt install rclone",
                              "last run": "Offsite box sync failed last time: journalctl -u offsite-sync -n 50",
                              }.get(what, f"Offsite box {what}: {detail}"))
        return out, hints
    except Exception as e:
        return [f"<b>Offsite box</b> ⚠️ check failed: <code>{html.escape(str(e)[:120])}</code>"], []


# =============================================================
# 🆓 /freeleech — PrivIndex torrents that don't count against your ratio
# =============================================================
PX_INDEXER = _env("PX_INDEXER", "privindex")
# Torznab categories asked for: 2000 = movies, 5000 = TV (sub-categories included).
FREELEECH_CATEGORIES = [c.strip() for c in _env("FREELEECH_CATEGORIES", "2000,5000").split(",") if c.strip()]


def _guess_save_path(r: dict) -> str:
    """Shows / Movies folder for one result, from its Torznab category, else its title."""
    cats = r.get("categories") or []
    if any(5000 <= c < 6000 for c in cats) or _episode_group(r.get("title") or ""):
        return QBIT_SHOWS_PATH
    if any(2000 <= c < 3000 for c in cats):
        return QBIT_MOVIES_PATH
    return QBIT_SAVE_PATH


def find_freeleech(query: str = "", categories: list[str] | None = None,
                   raw: bool = False, seen: set | None = None) -> tuple[list[dict], int, str]:
    """Blocking. Ask Jackett's PrivIndex indexer (no query = its newest uploads) and keep
    the freeleech ones. Returns (freeleech results, how many were checked, error).
    categories: Torznab categories (default FREELEECH_CATEGORIES; [] = every category).
    raw: the query is PrivIndex search syntax (like tags:FREELEECH), not title words, so
    results aren't checked for its words.
    seen: gets every checked result's key, to count unique ones over several searches."""
    cats = FREELEECH_CATEGORIES if categories is None else categories
    if not JACKETT_API_KEY:
        return [], 0, "JACKETT_API_KEY is not configured"
    refresh_configured_indexers()
    ids = _configured_cache["ids"]
    if ids is not None and PX_INDEXER not in ids:
        return [], 0, "PrivIndex isn't set up in Jackett (log in with /trackers)"
    _status, results, err = _jackett_search_one(PX_INDEXER, query, cats or None)
    if err and not results:
        return [], 0, err
    results = merge_results(results if raw else _accept_results(PX_INDEXER, query, results), verbose=False)
    if seen is not None:
        seen.update(_result_dedupe_key(r) for r in results)
    free = []
    for r in results:
        r["private"] = True   # it came from the PrivIndex indexer
        if is_freeleech(r):
            r["save_path"] = _guess_save_path(r)
            free.append(r)
    free.sort(key=lambda r: -float(r.get("published") or 0))
    return free, len(results), ""


async def freeleech_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/freeleech [name] — PrivIndex freeleech: the newest uploads, or a search."""
    query = " ".join(context.args).strip()
    msg = await update.message.reply_text(
        "🆓 <b>PrivIndex freeleech</b>\n<i>🔎 Checking "
        + (f"PrivIndex for <b>{html.escape(query)}</b>" if query else "PrivIndex's newest uploads")
        + "…</i>", parse_mode="HTML")
    context.application.create_task(_run_freeleech(msg, context, query))


async def _run_freeleech(msg, context: ContextTypes.DEFAULT_TYPE, query: str) -> None:
    try:
        free, checked, err = await asyncio.to_thread(find_freeleech, query)
    except Exception as e:
        print(f"[freeleech] crashed: {e!r}")
        _report_bg("/freeleech", e, context)
        await _edit_msg(msg, f"❌ Freeleech check failed: <code>{html.escape(repr(e))}</code>",
                        parse_mode="HTML")
        return
    if err:
        await _edit_msg(msg, f"❌ {html.escape(err)}", parse_mode="HTML")
        return
    where = (f"for <b>{html.escape(query)}</b>" if query else "among the newest movies and TV")
    if not free:
        await _edit_msg(
            msg, f"🆓 No PrivIndex freeleech {where} right now"
                 + (f" ({checked} torrent(s) checked)." if checked else ".")
                 + "\n<i>Try <code>/freeleech &lt;name&gt;</code> to look for a title.</i>",
            parse_mode="HTML")
        return
    tag = _new_tag()
    pending_map = context.user_data.setdefault(PENDING_KEY, {})
    entry = {
        "query": "🆓 PrivIndex freeleech" + (f" · {query}" if query else ""),
        "parsed": {}, "results": free, "full_results": free, "page": 0,
        "media_type": None, "quality": None, "save_path": QBIT_SAVE_PATH,
        "notes": [f"{len(free)} of {checked} PrivIndex torrent(s) "
                  + (f"for {query!r}" if query else "(newest movies and TV)")
                  + " are freeleech: downloads don't count against your ratio, uploads do. Still seed them."],
        "by_episode": False, "detected": "", "freeleech_view": True,
        "sort": "new", "qf": [], "af": [],
        "bot_username": getattr(context.bot, "username", "") or "",
        "chat_id": getattr(msg, "chat_id", None),
        "message_id": getattr(msg, "message_id", None),
    }
    pending_map[tag] = entry
    _trim_pending(pending_map)
    text, kb = _build_results_view(tag, entry)
    await _edit_msg(msg, text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)


# =============================================================
# 🔌 REGISTER
# =============================================================
def register(app):
    # Register the dl: CallbackQueryHandler BEFORE the catch-all in gsbot2.py
    app.add_handler(CallbackQueryHandler(on_dl_callback, pattern=r"^dl:"), group=0)
    app.add_handler(CommandHandler("dl", dl_command))
    app.add_handler(CommandHandler(["ab", "audiobook"], ab_command))
    # Tracker-link taps arrive as "/start dlp_<tag>_<idx>". Registered here
    # (before gsbot2's plain /start handler) so it wins for that payload only.
    app.add_handler(CommandHandler(
        "start", dl_pick_deeplink,
        filters=filters.Regex(rf"^/start(@\w+)?\s+{PICK_DEEPLINK_PREFIX}")))
    app.add_handler(CommandHandler("trtest", trtest_command))
    app.add_handler(CommandHandler(["freeleech", "fl"], freeleech_command))

    print(f"✅ Torrent module registered  (build={TORRENT2_BUILD_TAG})")
    print(f"   • Jackett : {JACKETT_HOST}  (primary={JACKETT_INDEXERS}, "
          f"fallback={JACKETT_FALLBACK}, timeout={SEARCH_TIMEOUT}s)")
    print(f"   • qBit    : {QBIT_URL}  (user set: {bool(QBIT_USER)})")

