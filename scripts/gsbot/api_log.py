"""
api_log.py — a log of every web API call the bot makes  (/apilogs)
=================================================================
install() (called once from gsbot2.main) wraps urllib's opener, which every
module uses for Jackett, qBittorrent, Plex, Jellyfin, TMDb, Anthropic, GitHub,
Ollama and Hermes. Each call is counted per service and day (calls, errors,
time, HTTP codes), and the last calls and errors are kept with their path.

Never logged: query strings (that is where Plex / Jackett / TMDb keys go),
request or response bodies, headers, or any value of a key / token / password
setting (each one is replaced by *** wherever it shows up). Telegram's own
traffic (python-telegram-bot uses httpx, not urllib) and the claude / codex
CLIs are not in here: /usage covers the AI tools.

/apilogs                 every service: today, 7 days, last call, last error
/apilogs <service>       that service's recent calls and errors
buttons                  ❌ errors · 🕘 recent · 🔑 keys · 🔄 refresh

Kept 30 days in api_log.json (bot state, git-ignored). Never raises.
Callback prefix "ak:".
"""
from __future__ import annotations

import atexit
import html
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes

BOT_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_FILE = os.path.join(BOT_DIR, "api_log.json")
KEEP_DAYS = 30
RECENT_MAX = 300
ERRORS_MAX = 150
FLUSH_SECONDS = 20
OWNER_ID = int((os.environ.get("TELEGRAM_ALLOWED_USER_ID") or "0").strip() or "0")

_LOCK = threading.Lock()
_TLS = threading.local()
_STATE: dict = {}
_DIRTY = False
_LAST_FLUSH = 0.0
_INSTALLED = False

SECRET_NAME = re.compile(r"(API_KEY|TOKEN|PASS|PASSWORD|SECRET|PRIVATE_KEY|AUTH)$")
LABELS = {"jackett": "Jackett", "qbittorrent": "qBittorrent", "plex": "Plex", "jellyfin": "Jellyfin",
          "tmdb": "TMDb", "anthropic": "Anthropic", "github": "GitHub", "ollama": "Ollama (PC)",
          "hermes": "Hermes", "telegram": "Telegram", "openai": "OpenAI"}


# =============================================================
# which service, and making a URL safe to keep
# =============================================================
def _base(env: str, default: str) -> str:
    return (os.environ.get(env) or default).strip().rstrip("/").lower()


def _service_bases() -> list[tuple[str, str]]:
    """(url prefix, service), most specific first. Read each time: link-media-pc.sh can move them."""
    pairs = [(_base("JACKETT_HOST", "http://127.0.0.1:9117"), "jackett"),
             (_base("QBIT_URL", "http://127.0.0.1:8080"), "qbittorrent"),
             (_base("PLEX_URL", "http://127.0.0.1:32400"), "plex"),
             (_base("JELLYFIN_URL", "http://127.0.0.1:8096"), "jellyfin"),
             (_base("HERMES_URL", ""), "hermes"),
             (_base("LOCAL_AI_URL", ""), "ollama")]
    return [(b, s) for b, s in pairs if b]


HOSTS = {"api.themoviedb.org": "tmdb", "api.anthropic.com": "anthropic", "api.github.com": "github",
         "api.telegram.org": "telegram", "api.openai.com": "openai", "chatgpt.com": "openai"}
PORTS = {9117: "jackett", 8080: "qbittorrent", 32400: "plex", 8096: "jellyfin", 11434: "ollama"}


def service_of(url: str) -> str:
    low = (url or "").lower()
    for base, svc in _service_bases():
        if low.startswith(base):
            return svc
    try:
        p = urllib.parse.urlsplit(low)
        host = p.hostname or ""
        if host in HOSTS:
            return HOSTS[host]
        if p.port in PORTS:
            return PORTS[p.port]
        return host or "?"
    except ValueError:
        return "?"


def _secret_values() -> list[str]:
    vals = []
    for k, v in os.environ.items():
        v = (v or "").strip()
        if len(v) >= 6 and SECRET_NAME.search(k.upper()):
            vals.append(v)
            q = urllib.parse.quote(v, safe="")
            if q != v:
                vals.append(q)
    return sorted(set(vals), key=len, reverse=True)


_TOKENISH = re.compile(r"(?<![A-Za-z0-9])(?=[A-Za-z0-9_\-]*\d)[A-Za-z0-9_\-]{24,}(?![A-Za-z0-9])")


def scrub(text: str) -> str:
    """Remove every key / token / password value, a Telegram bot token, and long token-like strings."""
    s = str(text or "")
    for v in _secret_values():
        s = s.replace(v, "***")
    s = re.sub(r"bot\d+:[A-Za-z0-9_\-]+", "bot***", s)
    s = re.sub(r"(?i)(api[_-]?key|token|apikey|password|pass|secret|auth)=[^&\s]+", r"\1=***", s)
    return _TOKENISH.sub("***", s)


def safe_url(url: str) -> tuple[str, str]:
    """(host[:port], path) without query string, fragment or user:password, scrubbed."""
    try:
        p = urllib.parse.urlsplit(str(url or ""))
        host = p.hostname or ""
        if p.port:
            host += f":{p.port}"
        return scrub(host), scrub(p.path or "/")[:120]
    except ValueError:
        return "?", "?"


# =============================================================
# recording
# =============================================================
def _empty() -> dict:
    return {"days": {}, "recent": [], "errors": [], "last": {}}


def _load() -> dict:
    try:
        with open(LOG_FILE, encoding="utf-8") as fh:
            d = json.load(fh)
        if isinstance(d, dict):
            base = _empty()
            base.update({k: d[k] for k in base if isinstance(d.get(k), type(base[k]))})
            return base
    except (OSError, ValueError):
        pass
    return _empty()


def flush(force: bool = False) -> None:
    global _DIRTY, _LAST_FLUSH
    try:
        with _LOCK:
            if not _DIRTY or (not force and time.time() - _LAST_FLUSH < FLUSH_SECONDS):
                return
            cutoff = (datetime.now() - timedelta(days=KEEP_DAYS)).strftime("%Y-%m-%d")
            _STATE["days"] = {d: v for d, v in _STATE.get("days", {}).items() if d >= cutoff}
            tmp = LOG_FILE + ".tmp"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(_STATE, fh)
            os.replace(tmp, LOG_FILE)
            _DIRTY, _LAST_FLUSH = False, time.time()
    except Exception as e:  # noqa: BLE001 — logging must never break an API call
        print(f"[apilog] can't save: {e}")


def record(url: str, method: str = "GET", status: int | None = None, ms: float = 0.0,
           error: str | None = None) -> None:
    """One finished call. status None = no HTTP answer (timeout, refused…). Never raises."""
    global _DIRTY
    try:
        svc = service_of(url)
        host, path = safe_url(url)
        failed = bool(error) or status is None or status >= 400
        now = time.time()
        row = {"t": round(now, 1), "svc": svc, "m": (method or "GET")[:7], "host": host, "path": path,
               "st": status, "ms": int(ms)}
        if error:
            row["err"] = scrub(error)[:200]
        with _LOCK:
            if not _STATE:
                _STATE.update(_load())
            day = _STATE["days"].setdefault(datetime.now().strftime("%Y-%m-%d"), {})
            c = day.setdefault(svc, {"n": 0, "err": 0, "ms": 0, "codes": {}})
            c["n"] += 1
            c["err"] += int(failed)
            c["ms"] += int(ms)
            code = str(status) if status is not None else "none"
            c["codes"][code] = c["codes"].get(code, 0) + 1
            _STATE["recent"] = (_STATE["recent"] + [row])[-RECENT_MAX:]
            last = _STATE["last"].setdefault(svc, {})
            last["t"] = row["t"]
            if failed:
                _STATE["errors"] = (_STATE["errors"] + [row])[-ERRORS_MAX:]
                last["err_t"], last["err"] = row["t"], row.get("err") or f"HTTP {status}"
            else:
                last["ok_t"] = row["t"]
            _DIRTY = True
        flush(force=failed)
    except Exception as e:  # noqa: BLE001
        print(f"[apilog] can't record: {e}")


def install() -> None:
    """Wrap urllib's OpenerDirector.open (urlopen and build_opener both go through it)."""
    global _INSTALLED
    if _INSTALLED:
        return
    orig = urllib.request.OpenerDirector.open

    def open_logged(self, fullurl, *args, **kwargs):
        if getattr(_TLS, "depth", 0):           # a redirect inside a call we already time
            return orig(self, fullurl, *args, **kwargs)
        if isinstance(fullurl, urllib.request.Request):
            url, method = fullurl.full_url, fullurl.get_method()
        else:
            data = args[0] if args else kwargs.get("data")
            url, method = str(fullurl), "POST" if data is not None else "GET"
        t0 = time.monotonic()
        _TLS.depth = 1
        try:
            resp = orig(self, fullurl, *args, **kwargs)
        except urllib.error.HTTPError as e:
            record(url, method, e.code, (time.monotonic() - t0) * 1000, f"HTTP {e.code} {e.reason}")
            raise
        except Exception as e:  # noqa: BLE001 — logged, then re-raised unchanged
            reason = getattr(e, "reason", None) or e
            record(url, method, None, (time.monotonic() - t0) * 1000, f"{type(e).__name__}: {reason}")
            raise
        finally:
            _TLS.depth = 0
        status = getattr(resp, "status", None) or (resp.getcode() if hasattr(resp, "getcode") else None)
        record(url, method, status or 200, (time.monotonic() - t0) * 1000)
        return resp

    urllib.request.OpenerDirector.open = open_logged
    atexit.register(flush, True)
    _INSTALLED = True
    print("✅ API call log on (urllib)")


def snapshot() -> dict:
    with _LOCK:
        if not _STATE:
            _STATE.update(_load())
        return json.loads(json.dumps(_STATE))


# =============================================================
# 📒 views
# =============================================================
def _ago(t: float | None) -> str:
    if not t:
        return "never"
    s = max(0, time.time() - t)
    if s < 90:
        return f"{int(s)}s ago"
    if s < 5400:
        return f"{int(s // 60)}m ago"
    if s < 172800:
        return f"{int(s // 3600)}h ago"
    return f"{int(s // 86400)}d ago"


def _label(svc: str) -> str:
    return LABELS.get(svc, svc)


def _sum(days: dict, since: str) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for d, svcs in days.items():
        if d < since:
            continue
        for svc, c in svcs.items():
            o = out.setdefault(svc, {"n": 0, "err": 0, "ms": 0})
            for k in o:
                o[k] += int(c.get(k, 0))
    return out


def summary_text() -> str:
    st = snapshot()
    today = datetime.now().strftime("%Y-%m-%d")
    week = (datetime.now() - timedelta(days=6)).strftime("%Y-%m-%d")
    t, w = _sum(st["days"], today), _sum(st["days"], week)
    svcs = sorted(set(w) | set(st["last"]), key=lambda s: -w.get(s, {}).get("n", 0))
    if not svcs:
        return ("📒 <b>API calls</b>\n\nNothing logged yet. Calls show up here as the bot makes them "
                "(searches, downloads, Plex checks…).")
    rows = [f"{'service':<12}{'today':>11}{'7 days':>13}  last"]
    for s in svcs:
        a, b = t.get(s, {"n": 0, "err": 0}), w.get(s, {"n": 0, "err": 0, "ms": 0})
        today_s = f"{a['n']}" + (f"/{a['err']}✗" if a["err"] else "")
        week_s = f"{b['n']}" + (f"/{b['err']}✗" if b["err"] else "")
        rows.append(f"{_label(s)[:11]:<12}{today_s:>11}{week_s:>13}  {_ago(st['last'].get(s, {}).get('t'))}")
    lines = ["📒 <b>API calls</b>  <i>(n/✗ = calls/errors)</i>", "<pre>" + html.escape("\n".join(rows)) + "</pre>"]
    bad = []
    for s in svcs:
        last = st["last"].get(s, {})
        if last.get("err_t") and last["err_t"] >= last.get("ok_t", 0):
            bad.append(f"🔴 {html.escape(_label(s))}: failing since {_ago(last['err_t'])}: "
                       f"<code>{html.escape(str(last.get('err', ''))[:120])}</code>")
        elif last.get("err_t") and time.time() - last["err_t"] < 86400:
            bad.append(f"🟡 {html.escape(_label(s))}: error {_ago(last['err_t'])}, OK since")
    if bad:
        lines += ["", *bad]
    slow = [(s, w[s]["ms"] / max(1, w[s]["n"])) for s in w if w[s]["n"]]
    slow = [x for x in sorted(slow, key=lambda x: -x[1]) if x[1] >= 1500][:3]
    if slow:
        lines.append("🐢 slowest: " + ", ".join(f"{html.escape(_label(s))} {ms / 1000:.1f}s avg" for s, ms in slow))
    lines.append("\n<i>Paths only: no query strings, bodies or key values are kept. Claude/Codex: /usage</i>")
    return "\n".join(lines)


def _rows_text(title: str, rows: list[dict], limit: int = 20) -> str:
    rows = rows[-limit:][::-1]
    if not rows:
        return f"{title}\n\nNothing yet."
    out = [title, ""]
    for r in rows:
        st = r.get("st")
        icon = "🔴" if (r.get("err") or st is None or (st or 0) >= 400) else "🟢"
        when = datetime.fromtimestamp(r.get("t", 0)).strftime("%d/%m %H:%M")
        line = (f"{icon} {when} <b>{html.escape(_label(r.get('svc', '?')))}</b> {html.escape(r.get('m', ''))} "
                f"<code>{html.escape(r.get('path', ''))}</code> {st if st is not None else '—'} · {r.get('ms', 0)} ms")
        if r.get("err"):
            line += f"\n    <i>{html.escape(r['err'][:160])}</i>"
        out.append(line)
    return "\n".join(out)


def errors_text(svc: str | None = None) -> str:
    rows = [r for r in snapshot()["errors"] if not svc or r.get("svc") == svc]
    return _rows_text("❌ <b>Last API errors</b>" + (f" · {html.escape(_label(svc))}" if svc else ""), rows, 15)


def recent_text(svc: str | None = None) -> str:
    rows = [r for r in snapshot()["recent"] if not svc or r.get("svc") == svc]
    return _rows_text("🕘 <b>Last API calls</b>" + (f" · {html.escape(_label(svc))}" if svc else ""), rows, 20)


def _kb(svc: str = "") -> InlineKeyboardMarkup:
    s = f":{svc}" if svc else ""
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("❌ Errors", callback_data=f"ak:err{s}"),
         InlineKeyboardButton("🕘 Recent", callback_data=f"ak:rec{s}")],
        [InlineKeyboardButton("📒 Summary", callback_data="ak:sum"),
         InlineKeyboardButton("🔑 Keys", callback_data="ak:keys"),
         InlineKeyboardButton("🔄", callback_data=f"ak:sum{s}" if not svc else f"ak:rec{s}")],
    ])


def _owner(update: Update) -> bool:
    u = update.effective_user
    return bool(OWNER_ID) and u is not None and u.id == OWNER_ID


def _find_service(arg: str) -> str | None:
    a = arg.strip().lower()
    if not a:
        return None
    known = set(LABELS) | set(snapshot()["last"])
    for s in known:
        if a in (s.lower(), _label(s).lower()) or _label(s).lower().startswith(a):
            return s
    return a


async def apilogs_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _owner(update):
        await update.message.reply_text("🔒 /apilogs is owner-only.")
        return
    flush(force=True)
    svc = _find_service(" ".join(context.args or []))
    if svc:
        text = recent_text(svc) + "\n\n" + errors_text(svc)
    else:
        text = summary_text()
    await update.message.reply_text(text[:4000], parse_mode="HTML", reply_markup=_kb(svc or ""),
                                    disable_web_page_preview=True)


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not _owner(update):
        await q.answer("Owner only", show_alert=True)
        return
    await q.answer()
    _, action, *rest = q.data.split(":", 2)
    svc = rest[0] if rest else None
    if action == "keys":
        import keys_view
        text, kb = keys_view.overview(), keys_view.keyboard()
    else:
        text = {"err": errors_text, "rec": recent_text}.get(action, lambda _s: summary_text())(svc)
        kb = _kb(svc or "")
    try:
        await q.edit_message_text(text[:4000], parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
    except Exception:  # noqa: BLE001 — "message is not modified"
        pass


def register(app) -> None:
    app.add_handler(CommandHandler("apilogs", apilogs_cmd))
    app.add_handler(CallbackQueryHandler(on_button, pattern=r"^ak:"))
    print("✅ /apilogs registered (API call log)")
