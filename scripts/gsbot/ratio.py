"""
📊 ratio.py — your ratio on private indexers  (/ratio)
=================================================================
/ratio (📊 Tracker ratio in ⬇️ Get media) shows, per private indexer (PrivIndex, BookIndex):
  • Account: the ratio the tracker itself counts (uploaded ÷ downloaded on your account),
    read from the tracker's site. This is the number that matters for hit-and-run and invites.
      - PrivIndex has no API: the bot reads your profile page with your browser's PrivIndex
        cookie (PX_COOKIE, the "uid=…; pass=…" Cookie header) and PX_USERNAME. The cookie runs
        out now and then; the screen says so, and you copy a fresh one.
      - BookIndex: its JSON page (account.json) with a bkx_id (BKX_ID). A bkx_id only works
        from the IP (or ASN) it was made for: make one for the Pi's home IP, not the VPN's.
  • Offsite box: what the offsite box's qBittorrent uploaded and downloaded for that tracker's torrents
    that are still on it, with freeleech downloads left out the way the tracker leaves them out.
    qBittorrent doesn't know freeleech, so it's taken from what was true when the torrent was
    grabbed (freeleech can end later):
      - the bot's own grabs (/dl, /freeleech, 🏹 Hunt) get a qBittorrent tag from Jackett's download
        factor: freeleech / halfleech / not-freeleech (torrent2.ratio_tag)
      - Sonarr's and Radarr's grabs: their history's indexer flags (Freeleech, Halfleech, …) by infohash
      - 🏹 Hunt's category (px-hunt) lists freeleech only
    A torrent with none of these (grabbed before the tags, or outside the bot and Sonarr/Radarr) is
    counted in full, and the screen says how many. Still only this client's share of the account,
    so it's shown apart, never as the account ratio.
A tracker shows up when Jackett has it as a private indexer, or it has a cookie/bkx_id set, or the
offsite box holds its torrents. Account numbers are kept RATIO_CACHE_MIN (15) minutes; 🔄 Refresh reads
them again. 🏹 /hunt shows the PrivIndex account ratio in its notes when it's known.

Read-only on the trackers. The cookie and bkx_id come from the bot's .env and are added to /fix's log
redaction when this module loads. BookIndex can replace your bkx_id with a new one in its answer:
that one is kept in ratio_state.json (git-ignored, readable by the bot's user only) and used from then
on, until you put a different BKX_ID in .env.

Env: PX_COOKIE, PX_USERNAME, PX_PROFILE_URL (default the profile page), BKX_ID, RATIO_CACHE_MIN.
Callback prefix "rto:".
"""
from __future__ import annotations

import asyncio
import hashlib
import html
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, TelegramError
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes

import torrent2 as t

try:
    import fixer
except Exception:  # pragma: no cover
    fixer = None


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


OWNER_ID = int(_env("TELEGRAM_ALLOWED_USER_ID", "0") or "0")
PX_COOKIE = _env("PX_COOKIE")
PX_USERNAME = _env("PX_USERNAME")
PX_PROFILE_URL = _env("PX_PROFILE_URL", "https://www.privindex.example/profile/{user}/view")
BKX_ID = _env("BKX_ID")
BKX_URL = "https://www.bookindex.example/account.json?snatch_summary"
# BookIndex can hand back a new bkx_id (Set-Cookie) that replaces the old one. The newest is kept
# here (git-ignored, owner-only), tied to the .env value it came from: a new BKX_ID in .env wins.
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ratio_state.json")
try:
    CACHE_S = max(1.0, float(_env("RATIO_CACHE_MIN", "15"))) * 60
except ValueError:
    CACHE_S = 15 * 60
TIMEOUT = 20
# PrivIndex sits behind Cloudflare, which turns away a script's User-Agent
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0 Safari/537.36")

TRACKERS = {
    "privindex": {"name": "PrivIndex", "icon": "🎬"},
    "bookindex": {"name": "BookIndex", "icon": "🎧"},
}

if fixer is not None:   # never let a cookie reach a log
    for _v in (PX_COOKIE, BKX_ID):
        if _v:
            fixer.add_secret(_v)
            for _part in re.findall(r"=([^;\s]{6,})", _v):
                fixer.add_secret(_part)

_cache: dict[str, dict] = {}
_lock = threading.Lock()


# =============================================================
# 🔢 sizes
# =============================================================
_UNITS = {"K": 1024, "M": 1024 ** 2, "G": 1024 ** 3,
          "T": 1024 ** 4, "P": 1024 ** 5, "E": 1024 ** 6}


def parse_size(num: str, unit: str) -> int:
    """("1,234.5", "GiB") → bytes. Trackers count in 1024s even when they write GB."""
    n = float(num.replace(",", ""))
    u = unit.upper()
    return int(n * (1 if u.startswith("B") else _UNITS.get(u[:1], 1)))


def human(n: float) -> str:
    for unit, div in (("TB", 1024 ** 4), ("GB", 1024 ** 3), ("MB", 1024 ** 2)):
        if abs(n) >= div:
            return f"{n / div:.2f} {unit}" if unit == "TB" else f"{n / div:.1f} {unit}"
    return f"{n / 1024:.0f} KB"


def ratio_of(up: float, down: float) -> float | None:
    """None = infinite (nothing downloaded)."""
    return None if down <= 0 else up / down


def fmt_ratio(r: float | None) -> str:
    return "∞" if r is None else f"{r:.2f}"


# =============================================================
# 🎬 PrivIndex: profile page with your cookie
# =============================================================
_SIZE = r"(\d[\d,]*(?:\.\d+)?)\s*((?:[KMGTPE]i?B)|bytes?|B)\b"
# Labels are often icons: their title/alt text is put back in as words before the tags go.
_ATTR = re.compile(r"""<[^>]*?\b(?:title|alt|aria-label|data-original-title|data-bs-original-title)\s*=\s*["']([^"']*)["'][^>]*>""",
                   re.I)
_GAP = r"[^\w]{0,15}?"   # ":", "|", spaces, arrows; never a word between label and value


def page_text(page: str) -> str:
    page = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", page)
    page = _ATTR.sub(lambda m: f" {m.group(1)} ", page)
    page = re.sub(r"<[^>]+>", " ", page)
    return re.sub(r"\s+", " ", html.unescape(page)).strip()


def parse_px_page(page: str) -> dict:
    """{"up", "down", "ratio"} from a PrivIndex page (profile, or any page with the stats bar).
    Raises ValueError with what to do when the page isn't one."""
    low = page.lower()
    if "just a moment" in low and ("cloudflare" in low or "cf-chl" in low or "challenge" in low):
        raise ValueError("Cloudflare stopped the bot before PrivIndex's page (try again later).")
    text = page_text(page)
    up = re.search(r"\bUpload(?:ed)?\b" + _GAP + _SIZE, text, re.I)
    down = re.search(r"\bDownload(?:ed)?\b" + _GAP + _SIZE, text, re.I)
    rat = re.search(r"\bRatio\b" + _GAP + r"(∞|Inf(?:inity)?|\d[\d,]*(?:\.\d+)?)", text, re.I)
    if not (up and down):
        if re.search(r"""name=["']password["']""", page, re.I) or "/user/account/login" in low:
            raise ValueError("PrivIndex asked for a login: PX_COOKIE has run out. "
                             "Copy a fresh Cookie header from your browser into the bot's .env.")
        raise ValueError("PrivIndex's page has no uploaded/downloaded numbers the bot can read.")
    u, d = parse_size(*up.groups()), parse_size(*down.groups())
    r = ratio_of(u, d)
    if rat:
        v = rat.group(1)
        r = None if v.startswith(("∞", "I", "i")) else float(v.replace(",", ""))
    return {"up": u, "down": d, "ratio": r}


def _http_get(url: str, cookie: str, accept: str = "text/html") -> tuple[int, str, str, list[str]]:
    """(status, final URL, body, Set-Cookie headers)."""
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Cookie": cookie, "Accept": accept,
                                               "Accept-Language": "en-US,en;q=0.9"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return (r.status, r.geturl(), r.read(2_000_000).decode("utf-8", "replace"),
                    r.headers.get_all("Set-Cookie") or [])
    except urllib.error.HTTPError as e:
        try:
            body = e.read(200_000).decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            body = ""
        return e.code, getattr(e, "url", "") or url, body, (e.headers.get_all("Set-Cookie") if e.headers else None) or []


def px_url() -> str:
    if "{user}" in PX_PROFILE_URL:
        if not PX_USERNAME:
            return "https://www.privindex.example/"
        return PX_PROFILE_URL.replace("{user}", urllib.parse.quote(PX_USERNAME))
    return PX_PROFILE_URL


def fetch_px() -> dict:
    """Blocking. The account's numbers, or {"error"} / {"missing"}."""
    if not PX_COOKIE:
        return {"missing": "Add PX_COOKIE (and PX_USERNAME) to the bot's .env to see your account ratio."}
    try:
        status, final, body, _cookies = _http_get(px_url(), PX_COOKIE)
    except Exception as e:  # noqa: BLE001
        return {"error": f"can't reach PrivIndex ({type(e).__name__})"}
    if "/user/account/login" in (final or "").lower():
        return {"error": "PrivIndex asked for a login: PX_COOKIE has run out. "
                         "Copy a fresh Cookie header from your browser into the bot's .env."}
    try:
        got = parse_px_page(body)
    except ValueError as e:
        msg = str(e)
        if status >= 400 and "Cloudflare" not in msg:
            msg = f"PrivIndex answered HTTP {status}. " + msg
        return {"error": msg}
    return got


# =============================================================
# 🎧 BookIndex: account.json with a bkx_id
# =============================================================
def parse_bkx(body: str) -> dict:
    try:
        data = json.loads(body)
    except ValueError:
        raise ValueError("BookIndex didn't take BKX_ID. A bkx_id only works from the IP (or ASN) it "
                         "was made for: make one for the Pi's home IP (Preferences → Security).") from None
    if not isinstance(data, dict) or not data.get("username"):
        raise ValueError("BookIndex didn't take BKX_ID (no account in its answer).")
    up = int(data.get("uploaded_bytes") or 0)
    down = int(data.get("downloaded_bytes") or 0)
    out = {"up": up, "down": down, "ratio": ratio_of(up, down)}
    if data.get("classname"):
        out["class"] = str(data["classname"])
    if data.get("seedbonus") is not None:
        try:
            out["bonus"] = int(float(data["seedbonus"]))
        except (TypeError, ValueError):
            pass
    return out


def _env_tag(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:16]


def _secret(value: str) -> None:
    if fixer is not None and value:
        fixer.add_secret(value)


def bkx_cookie() -> str:
    """The bkx_id to send: the newest BookIndex handed back for the BKX_ID now in .env, else BKX_ID."""
    try:
        with open(STATE_FILE, encoding="utf-8") as fh:
            st = json.load(fh).get("bkx") or {}
    except (OSError, ValueError, AttributeError):
        st = {}
    if st.get("from") == _env_tag(BKX_ID) and st.get("bkx_id"):
        _secret(st["bkx_id"])
        return str(st["bkx_id"])
    return BKX_ID


def new_bkx_id(set_cookies: list[str]) -> str:
    for header in set_cookies:
        m = re.match(r"\s*bkx_id=([^;\s]+)", header)
        if m and m.group(1) not in ("deleted", '""'):
            return m.group(1)
    return ""


def save_bkx_id(value: str) -> None:
    """Keep a rotated bkx_id (owner-only file, never in git, redacted from logs)."""
    _secret(value)
    data = {"bkx": {"from": _env_tag(BKX_ID), "bkx_id": value, "at": int(time.time())}}
    tmp = STATE_FILE + ".tmp"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        os.replace(tmp, STATE_FILE)
    except OSError as e:
        print(f"[ratio] couldn't keep the new bkx_id: {type(e).__name__}")


def fetch_bkx() -> dict:
    if not BKX_ID:
        return {"missing": "Add BKX_ID to the bot's .env to see your account ratio."}
    sent = bkx_cookie()
    try:
        status, _final, body, cookies = _http_get(BKX_URL, f"bkx_id={sent}", accept="application/json")
    except Exception as e:  # noqa: BLE001
        return {"error": f"can't reach BookIndex ({type(e).__name__})"}
    fresh = new_bkx_id(cookies)
    if fresh and fresh != sent:
        save_bkx_id(fresh)
    try:
        return parse_bkx(body)
    except ValueError as e:
        return {"error": (f"HTTP {status}. " if status >= 400 else "") + str(e)}


FETCHERS = {"privindex": fetch_px, "bookindex": fetch_bkx}


def has_login(tid: str) -> bool:
    return bool(PX_COOKIE if tid == "privindex" else BKX_ID if tid == "bookindex" else "")


def account(tid: str, force: bool = False) -> dict:
    """Blocking. The tracker's own numbers for your account, cached CACHE_S; adds "at"."""
    with _lock:
        hit = _cache.get(tid)
        if hit and not force and time.time() - hit["at"] < CACHE_S:
            return dict(hit)
    got = dict(FETCHERS[tid](), at=time.time())
    if "missing" not in got:
        with _lock:
            _cache[tid] = got
    return got


# =============================================================
# ☁️ the offsite box's share, from its qBittorrent
# =============================================================
def tracker_of(row: dict) -> str:
    """"privindex" / "bookindex" for a qBittorrent torrent of those trackers, else ""."""
    if t.is_privindex(row):
        return "privindex"
    tr = " ".join(str(row.get(k) or "") for k in ("tracker", "magnet_uri", "category")).lower()
    return "bookindex" if ("bookindex" in tr or "bkx" in tr.split()) else ""


# How much of a download the tracker counts, by the tag the bot gives its grabs (torrent2.ratio_tag)
TAG_FACTORS = {"freeleech": 0.0, "halfleech": 0.5, "not-freeleech": 1.0}
# Indexer flag names (Sonarr/Radarr, from Jackett's download factor) → how much counts
FLAG_FACTORS = {"freeleech": 0.0, "freeleech75": 0.25, "halfleech": 0.5, "freeleech25": 0.75}
HUNT_CATEGORY = _env("HUNT_CATEGORY", "px-hunt")   # 🏹 Hunt lists freeleech only
_arr_cache: dict = {"at": 0.0, "factors": {}}


def _norm_flag(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (name or "").lower().strip().removeprefix("g_"))


def flag_factor(value, options: dict[int, str] | None = None) -> float | None:
    """Sonarr/Radarr's indexer flags of a grab → share of the download the tracker counts
    (1.0 = all). Names ("G_Freeleech, G_Scene") or a number, read with the app's own flag list
    (the numbers differ between Sonarr and Radarr). None = the grab has no flags recorded."""
    if value is None or str(value).strip() == "":
        return None
    text = str(value).strip()
    if text.lstrip("-").isdigit():
        n = int(text)
        names = [name for bit, name in (options or {}).items() if bit and n & bit]
        if n and not names:
            return None           # a number we can't read without the app's list
    else:
        names = text.split(",")
    factors = [FLAG_FACTORS[f] for f in map(_norm_flag, names) if f in FLAG_FACTORS]
    return min(factors) if factors else 1.0


def _flag_options(app: str) -> dict[int, str]:
    """{flag number: name} from the app's custom format schema (IndexerFlagSpecification)."""
    import arr_watchlist
    try:
        spec = arr_watchlist.pick_schema(arr_watchlist.call(app, "/api/v3/customformat/schema", timeout=15),
                                         "IndexerFlagSpecification") or {}
    except Exception:  # noqa: BLE001
        return {}
    field = next((f for f in spec.get("fields") or [] if f.get("name") == "value"), {})
    out = {}
    for o in field.get("selectOptions") or []:
        try:
            out[int(o.get("value"))] = str(o.get("name") or "")
        except (TypeError, ValueError):
            pass
    return out


def history_factors(records: list[dict], options: dict[int, str] | None = None) -> dict[str, float]:
    """{infohash (lower): counted share} from Sonarr/Radarr "grabbed" history records."""
    out: dict[str, float] = {}
    for r in records or []:
        if not isinstance(r, dict) or str(r.get("eventType") or "").lower() not in ("grabbed", "1"):
            continue
        h = str(r.get("downloadId") or "").lower()
        data = {str(k).lower(): v for k, v in (r.get("data") or {}).items()}
        f = flag_factor(data.get("indexerflags"), options)
        if h and f is not None and h not in out:   # newest first: the latest grab wins
            out[h] = f
    return out


def arr_factors(force: bool = False) -> dict[str, float]:
    """Blocking, cached CACHE_S. What Sonarr's and Radarr's grabs counted, by infohash (best-effort:
    an app that's off or has no key adds nothing)."""
    if not force and _arr_cache["factors"] and time.time() - _arr_cache["at"] < CACHE_S:
        return dict(_arr_cache["factors"])
    out: dict[str, float] = {}
    try:
        import arr_watchlist
    except Exception:  # noqa: BLE001
        return out
    for app in ("sonarr", "radarr"):
        try:
            if not arr_watchlist.api_key(app):
                continue
            page = arr_watchlist.call(app, "/api/v3/history?page=1&pageSize=1000&eventType=1"
                                           "&sortKey=date&sortDirection=descending", timeout=20) or {}
        except Exception as e:  # noqa: BLE001
            print(f"[ratio] {app} history: {type(e).__name__}")
            continue
        records = page.get("records") if isinstance(page, dict) else page
        need_opts = any(str(v).strip().isdigit() for x in records or [] if isinstance(x, dict)
                        for k, v in (x.get("data") or {}).items() if str(k).lower() == "indexerflags")
        for h, f in history_factors(records or [], _flag_options(app) if need_opts else None).items():
            out.setdefault(h, f)
    _arr_cache.update(at=time.time(), factors=out)
    return dict(out)


def counted_share(row: dict, arr: dict[str, float]) -> tuple[float | None, str]:
    """(share of this torrent's download the tracker counts, where that's known from).
    None = no record: it was grabbed before the bot tagged grabs, or outside the bot and
    Sonarr/Radarr."""
    tags = {x.strip().lower() for x in str(row.get("tags") or "").split(",") if x.strip()}
    for tag, f in TAG_FACTORS.items():
        if tag in tags:
            return f, "tag"
    h = str(row.get("hash") or "").lower()
    if h in arr:
        return arr[h], "arr"
    if HUNT_CATEGORY and (row.get("category") or "").lower() == HUNT_CATEGORY.lower():
        return 0.0, "hunt"    # 🏹 Hunt only ever lists freeleech
    return None, ""


def offsite_totals(rows: list[dict], arr: dict[str, float] | None = None) -> dict[str, dict]:
    """Per tracker: up, down (all qBittorrent downloaded), counted (down without the freeleech part;
    no record = counted in full, as the tracker would unless it was freeleech), free (left out),
    unknown (torrents with no record), n."""
    out: dict[str, dict] = {}
    for row in rows:
        tid = tracker_of(row)
        if not tid:
            continue
        s = out.setdefault(tid, {"up": 0, "down": 0, "counted": 0, "free": 0, "unknown": 0, "n": 0})
        down = int(row.get("downloaded") or 0)
        share, _src = counted_share(row, arr or {})
        if share is None:
            s["unknown"] += 1
            share = 1.0
        s["up"] += int(row.get("uploaded") or 0)
        s["down"] += down
        s["counted"] += int(down * share)
        s["free"] += down - int(down * share)
        s["n"] += 1
    return out


def offsite_rows() -> tuple[list[dict] | None, bool]:
    """(the offsite box's torrents, offline). None when the offsite box isn't set up."""
    try:
        if not t.offsite_listing_on():
            return None, False
        rows = t.offsite_downloads()
    except Exception:  # noqa: BLE001
        return None, False
    return rows, any(r.get("_sb_offline") for r in rows)


# =============================================================
# 🖼 the screen
# =============================================================
def trackers_to_show(offsite: dict[str, dict]) -> list[str]:
    private = set(getattr(t, "_configured_cache", {}).get("private") or ())
    return [tid for tid in TRACKERS if tid in private or has_login(tid) or tid in offsite]


def snapshot(force: bool = False) -> dict:
    """Blocking. Everything the screen needs."""
    try:
        t.refresh_configured_indexers()
    except Exception:  # noqa: BLE001 — Jackett down: still show what's known
        pass
    rows, offline = offsite_rows()
    sb = offsite_totals(rows or [], arr_factors(force) if rows else {})
    shown = trackers_to_show(sb)
    return {"at": time.time(), "trackers": shown,
            "accounts": {tid: account(tid, force) for tid in shown},
            "offsite": sb, "offsite_on": rows is not None, "offsite_offline": offline}


def _ago(at: float, now: float) -> str:
    s = max(0, int(now - at))
    return "just now" if s < 60 else f"{s // 60} min ago" if s < 3600 else f"{s // 3600} h ago"


def account_line(acc: dict, now: float | None = None) -> str:
    now = now or time.time()
    if acc.get("missing"):
        return f"<i>{html.escape(acc['missing'])}</i>"
    if acc.get("error"):
        return f"⚠️ <i>{html.escape(acc['error'])}</i>"
    line = (f"<b>{fmt_ratio(acc['ratio'])}</b>  ⬆️ {human(acc['up'])} · ⬇️ {human(acc['down'])}")
    extra = []
    if acc.get("class"):
        extra.append(html.escape(acc["class"]))
    if acc.get("bonus") is not None:
        extra.append(f"bonus {acc['bonus']:,}")
    if extra:
        line += " · " + " · ".join(extra)
    return line + f"  <i>({_ago(acc['at'], now)})</i>"


def render(snap: dict) -> tuple[str, InlineKeyboardMarkup]:
    now = time.time()
    lines = ["📊 <b>Private indexer ratio</b>", ""]
    if not snap["trackers"]:
        lines.append("No private indexer set up yet. Log in to one with /trackers, then add its "
                     "cookie for the account ratio (see the bot's README).")
    for tid in snap["trackers"]:
        meta = TRACKERS[tid]
        lines.append(f"{meta['icon']} <b>{meta['name']}</b>")
        lines.append("🔐 Account: " + account_line(snap["accounts"][tid], now))
        sb = snap["offsite"].get(tid)
        if sb:
            lines.append(offsite_line(sb))
        elif snap["offsite_on"]:
            lines.append("☁️ Offsite box: none of its torrents there now")
        lines.append("")
    if any(snap["offsite"].get(tid) for tid in snap["trackers"]):
        lines.append("<i>Account is what the tracker counts. Offsite box is only what its qBittorrent did for "
                     "torrents still on it, with freeleech downloads left out as they were when grabbed "
                     "(the bot's tag, or Sonarr/Radarr's freeleech flag). A torrent with neither is counted "
                     "in full.</i>")
    if snap.get("offsite_offline"):
        lines.append("<i>The offsite box isn't answering: its numbers are from the last time it did.</i>")
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔄 Refresh", callback_data="rto:ref")]])
    return "\n".join(lines).rstrip(), kb


def offsite_line(sb: dict) -> str:
    n = sb["n"]
    line = (f"☁️ Offsite box: {fmt_ratio(ratio_of(sb['up'], sb.get('counted', sb['down'])))}  "
            f"⬆️ {human(sb['up'])} · ⬇️ {human(sb.get('counted', sb['down']))}")
    if sb.get("free"):
        line += f" (+{human(sb['free'])} freeleech, not counted)"
    line += f" · {n} torrent{'s' if n != 1 else ''}"
    if sb.get("unknown"):
        line += f"\n   <i>{sb['unknown']} with no freeleech record, counted in full</i>"
    return line


def hunt_line() -> str:
    """Blocking. One line for 🏹 Hunt's notes ("" when the account ratio isn't known)."""
    if not PX_COOKIE:
        return ""
    acc = account("privindex")
    if acc.get("error") or acc.get("missing"):
        return ""
    return (f"Your PrivIndex ratio: {fmt_ratio(acc['ratio'])} "
            f"(⬆️ {human(acc['up'])} · ⬇️ {human(acc['down'])}).")


# =============================================================
# 🤖 handlers
# =============================================================
def _is_owner(update: Update) -> bool:
    u = update.effective_user
    return not OWNER_ID or (u is not None and u.id == OWNER_ID)


async def ratio_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_owner(update):
        return
    msg = await update.effective_message.reply_text("📊 <b>Private indexer ratio</b>\n<i>Reading…</i>",
                                                    parse_mode="HTML")
    try:
        snap = await asyncio.to_thread(snapshot)
    except Exception as e:  # noqa: BLE001
        print(f"[ratio] failed: {e!r}")
        await t._edit_msg(msg, f"❌ Ratio failed: <code>{html.escape(type(e).__name__)}</code>", parse_mode="HTML")
        return
    text, kb = render(snap)
    await t._edit_msg(msg, text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not _is_owner(update):
        await q.answer("Not allowed.", show_alert=True)
        return
    try:
        await q.answer("Reading…")
    except TelegramError:
        pass
    try:
        snap = await asyncio.to_thread(snapshot, True)
    except Exception as e:  # noqa: BLE001
        print(f"[ratio] refresh failed: {e!r}")
        return
    text, kb = render(snap)
    try:
        await q.edit_message_text(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            raise


def register(app) -> None:
    app.add_handler(CallbackQueryHandler(on_callback, pattern=r"^rto:"))
    app.add_handler(CommandHandler(["ratio", "trackerratio"], ratio_cmd))
    print(f"✅ /ratio registered  (PrivIndex account: {'cookie set' if PX_COOKIE else 'no PX_COOKIE'}, "
          f"BookIndex account: {'BKX_ID set' if BKX_ID else 'no BKX_ID'})")
