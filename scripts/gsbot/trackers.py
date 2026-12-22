"""
🔐 Private trackers for gsbot (PrivTracker, BookTracker, any Jackett tracker)
=================================================================
/trackers opens a panel where you log in to private trackers from Telegram.

How it works
  • The login is handed to Jackett (its admin API) — Jackett checks it with the
    site right away and keeps it. The bot itself never writes logins to disk.
  • Every message you send during a login is deleted from the chat as soon as
    it's read, and the values are added to /fix's log redaction.
  • Once a tracker is configured in Jackett, /dl (and the watchlist) search it
    automatically — see torrent2.indexer_chain(). Results are marked 🔐 and
    downloaded as .torrent files through Jackett (private torrents never get
    extra public trackers added).
  • /ab <title> searches audiobooks (BookTracker + public sites).

Env
  JACKETT_HOST / JACKETT_API_KEY   (shared with torrent2)
  JACKETT_ADMIN_PASSWORD           only if Jackett has an admin password set
  TELEGRAM_ALLOWED_USER_ID         only this user may manage logins

Callback prefix "tk:"
  tk:open · tk:add:<id> · tk:other · tk:skip · tk:cancel
  tk:test:<id> · tk:rm:<id> (confirm) · tk:RM:<id> (log out)
"""

from __future__ import annotations

import asyncio
import difflib
import html
import http.cookiejar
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
from telegram.ext import (ApplicationHandlerStop, CallbackQueryHandler, CommandHandler,
                          ContextTypes, MessageHandler, filters)

import torrent2 as torrent

try:
    import fixer
except Exception:  # pragma: no cover
    fixer = None


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name, default) or "").strip()


OWNER_ID = int(_env("TELEGRAM_ALLOWED_USER_ID", "0") or "0")
JACKETT_ADMIN_PASSWORD = _env("JACKETT_ADMIN_PASSWORD", "")
FLOW_KEY = "tk_flow"
FLOW_TTL = 15 * 60
PRIVATE_TYPES = ("private", "semi-private")

KNOWN = {
    "privtracker": {
        "name": "PrivTracker", "icon": "🎬", "what": "movies & shows",
        "help": ("Your PrivTracker <b>username</b> and <b>password</b>. If your account uses 2FA, "
                 "also the <b>Alt 2FA token</b> (PrivTracker → Profile → Alt 2FA Token) — "
                 "otherwise just skip that step."),
    },
    "booktracker": {
        "name": "BookTracker", "icon": "🎧", "what": "audiobooks & ebooks",
        "help": ("BookTracker logs in with a <b>bkt_id</b>, not your password:\n"
                 "1. booktracker.example → <b>Preferences → Security</b>\n"
                 "2. Create a session for the IP your Pi uses (pick <b>ASN-locked</b> if your "
                 "home IP changes)\n"
                 "3. Copy the long <code>bkt_id</code> value and send it here."),
    },
}
FIELD_PROMPTS = {
    "username": "👤 Send your <b>username</b>",
    "password": "🔑 Send your <b>password</b>",
    "alt2fatoken": "🔐 Send your <b>Alt 2FA token</b> — or tap ⏭ Skip if you don't use 2FA",
    "bkt_id": "🔑 Send your <b>bkt_id</b>",
}
_NOT_SECRET = {"username", "user", "email", "login"}
_REQUIRED = {"username", "password", "bkt_id"}


def _clean(text: str, limit: int = 300) -> str:
    text = re.sub(r"<[^>]+>", " ", str(text or ""))
    text = html.unescape(text)
    text = re.sub(r"(Exception \([^)]*\):\s*)", "", text)
    while True:  # Jackett loves "Error: Error: Error: …"
        new = re.sub(r"^\s*(Error:\s*)+", "", text)
        if new == text:
            break
        text = new
    text = re.sub(r"\s+", " ", text).strip()
    half = text[: len(text) // 2].strip()  # "X: X" → "X"
    if half and text.endswith(half) and len(text) > 20:
        text = half.rstrip(": ")
    return text[:limit]


# =============================================================
# Jackett admin API (the same API the Jackett web UI uses)
# =============================================================
class JackettAdminError(Exception):
    pass


class JackettAdmin:
    def __init__(self, base: str, password: str = "", timeout: int = 90):
        self.base = base.rstrip("/")
        self.password = password
        self.timeout = timeout
        self._jar = http.cookiejar.CookieJar()
        self._op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self._jar))
        self._ok = False
        self._lock = threading.Lock()
        self._all: list[dict] | None = None

    def _open(self, path: str, data: bytes | None = None, method: str | None = None,
              headers: dict | None = None) -> tuple[int, str, str, bytes]:
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"User-Agent": "DevOpsBot/2.0", **(headers or {})})
        try:
            with self._op.open(req, timeout=self.timeout) as r:
                return r.status, r.geturl(), r.headers.get("Content-Type", ""), r.read()
        except urllib.error.HTTPError as e:
            try:
                body = e.read()
            except Exception:
                body = b""
            return e.code, getattr(e, "url", "") or "", (e.headers or {}).get("Content-Type", ""), body
        except Exception as e:
            raise JackettAdminError(f"can't reach Jackett at {self.base} ({type(e).__name__}: {e})")

    def _login(self) -> None:
        _st, url, _ct, _ = self._open("/UI/Dashboard")
        if "/UI/Login" in url:
            if not self.password:
                raise JackettAdminError("Jackett has an admin password — add JACKETT_ADMIN_PASSWORD "
                                        "to the bot's env and restart")
            _st, url, _ct, _ = self._open(
                "/UI/Dashboard", data=urllib.parse.urlencode({"password": self.password}).encode(),
                method="POST", headers={"Content-Type": "application/x-www-form-urlencoded"})
            if "/UI/Login" in url:
                raise JackettAdminError("Jackett rejected JACKETT_ADMIN_PASSWORD")
        self._ok = True

    def api(self, method: str, path: str, body=None) -> tuple[int, bytes]:
        with self._lock:
            for attempt in (1, 2):
                if not self._ok:
                    self._login()
                data = json.dumps(body).encode() if body is not None else (b"" if method == "POST" else None)
                hdr = {"Content-Type": "application/json"} if body is not None else None
                st, url, ct, raw = self._open("/api/v2.0" + path, data=data, method=method, headers=hdr)
                if "/UI/Login" in url or (st < 400 and "text/html" in ct):
                    self._ok = False  # session expired → log in again once
                    if attempt == 1:
                        continue
                    raise JackettAdminError("Jackett keeps asking for a login — check JACKETT_ADMIN_PASSWORD")
                return st, raw
        raise JackettAdminError("unreachable")

    @staticmethod
    def _error_of(st: int, raw: bytes) -> str:
        try:
            d = json.loads(raw or b"{}")
        except Exception:
            d = {}
        if isinstance(d, dict) and d.get("error"):
            return _clean(d["error"])
        return f"HTTP {st}" + (f": {_clean(raw.decode('utf-8', 'replace'), 150)}" if raw else "")

    # ---- calls ----
    def configured(self) -> list[dict]:
        st, raw = self.api("GET", "/indexers?configured=true")
        if st != 200:
            raise JackettAdminError(f"listing indexers failed: {self._error_of(st, raw)}")
        return json.loads(raw)

    def all_indexers(self) -> list[dict]:
        if self._all is None:
            st, raw = self.api("GET", "/indexers?configured=false")
            if st != 200:
                raise JackettAdminError(f"listing indexers failed: {self._error_of(st, raw)}")
            self._all = [{k: x.get(k) for k in ("id", "name", "type", "description")} for x in json.loads(raw)]
        return self._all

    def get_config(self, tid: str) -> list[dict]:
        st, raw = self.api("GET", f"/indexers/{urllib.parse.quote(tid)}/config")
        try:
            cfg = json.loads(raw)
        except Exception:
            cfg = None
        if st != 200 or not isinstance(cfg, list):
            raise JackettAdminError(f"Jackett couldn't open the {tid} settings: {self._error_of(st, raw)}")
        return cfg

    def save_config(self, tid: str, cfg: list[dict]) -> tuple[bool, str]:
        st, raw = self.api("POST", f"/indexers/{urllib.parse.quote(tid)}/config", cfg)
        if 200 <= st < 300:
            return True, ""
        return False, self._error_of(st, raw)

    def test(self, tid: str) -> tuple[bool, str]:
        st, raw = self.api("POST", f"/indexers/{urllib.parse.quote(tid)}/test")
        if 200 <= st < 300 and b'"error"' not in (raw or b""):
            return True, ""
        return False, self._error_of(st, raw)

    def delete(self, tid: str) -> tuple[bool, str]:
        st, raw = self.api("DELETE", f"/indexers/{urllib.parse.quote(tid)}")
        if 200 <= st < 300:
            return True, ""
        return False, self._error_of(st, raw)


_ADMIN: JackettAdmin | None = None


def admin() -> JackettAdmin:
    global _ADMIN
    if _ADMIN is None:
        _ADMIN = JackettAdmin(torrent.JACKETT_HOST, JACKETT_ADMIN_PASSWORD)
    return _ADMIN


# =============================================================
# login fields
# =============================================================
_SKIP_TYPES = {"inputbool", "inputselect", "inputcheckbox", "inputtags", "displayinfo",
               "hiddendata", "displayimage"}


def login_fields(tid: str, cfg: list[dict]) -> list[dict]:
    out = []
    for f in cfg:
        fid, ftype = f.get("id") or "", (f.get("type") or "").lower()
        if fid in ("sitelink", "tags") or ftype in _SKIP_TYPES or not ftype.startswith("input"):
            continue
        name = f.get("name") or fid
        optional = bool(re.search(r"2fa|optional", fid + " " + name, re.I))
        if tid not in KNOWN:
            optional = optional or fid not in _REQUIRED
        out.append({"id": fid, "name": name, "secret": fid.lower() not in _NOT_SECRET,
                    "optional": optional and fid not in _REQUIRED})
    return out


def site_help(tid: str, cfg: list[dict]) -> str:
    if tid in KNOWN:
        return KNOWN[tid]["help"]
    infos = [_clean(f.get("value") or "", 350) for f in cfg
             if (f.get("type") or "") == "displayinfo" and f.get("value")]
    return html.escape(" · ".join(i for i in infos if i)[:500])


def find_indexer(text: str) -> tuple[dict | None, list[str]]:
    """Match a Jackett id or site name. Returns (indexer, suggestions)."""
    items = admin().all_indexers()
    low = text.strip().lower()
    for x in items:
        if low in ((x.get("id") or "").lower(), (x.get("name") or "").lower()):
            return x, []
    keys = {(x.get("name") or x["id"]).lower(): x["id"] for x in items}
    keys.update({x["id"].lower(): x["id"] for x in items})
    close = difflib.get_close_matches(low, list(keys), n=4, cutoff=0.6)
    return None, list(dict.fromkeys(keys[c] for c in close))


def save_login(tid: str, cfg: list[dict], values: dict) -> tuple[bool, str]:
    """Blocking. Fill the Jackett config, save (Jackett logs in to the site to
    check it), then refresh the bot's indexer list."""
    for f in cfg:
        if f.get("id") in values:
            f["value"] = values[f["id"]]
    ok, err = admin().save_config(tid, cfg)
    if ok:
        torrent.refresh_configured_indexers(force=True)
    return ok, err


# =============================================================
# Telegram UI
# =============================================================
def _is_owner(update: Update) -> bool:
    u = update.effective_user
    return not OWNER_ID or (u is not None and u.id == OWNER_ID)


def _label(tid: str, c: dict | None = None) -> str:
    return KNOWN.get(tid, {}).get("name") or (c or {}).get("name") or tid


async def render_panel(note: str = "") -> tuple[str, InlineKeyboardMarkup]:
    rows: list[list[InlineKeyboardButton]] = []
    lines = ["🔐 <b>Private trackers</b>",
             "<i>Logins are checked and kept by Jackett. Messages you send while logging in "
             "are deleted right away.</i>", ""]
    try:
        conf = await asyncio.to_thread(admin().configured)
    except JackettAdminError as e:
        lines.append(f"❌ {html.escape(str(e))}")
        if note:
            lines += ["", note]
        return "\n".join(lines), InlineKeyboardMarkup([[InlineKeyboardButton("🔄 Retry", callback_data="tk:open")]])
    by_id = {c["id"]: c for c in conf}
    for tid, k in KNOWN.items():
        c = by_id.get(tid)
        if c:
            err = _clean(c.get("last_error") or "", 160)
            lines.append(f"{'⚠️' if err else '✅'} <b>{k['name']}</b> — "
                         f"{'login problem' if err else 'logged in'} · {k['icon']} {k['what']}")
            if err:
                lines.append(f"   <i>{html.escape(err)}</i>")
            rows.append([InlineKeyboardButton(f"🧪 Test {k['name']}", callback_data=f"tk:test:{tid}"),
                         InlineKeyboardButton("🔑 Re-login", callback_data=f"tk:add:{tid}"),
                         InlineKeyboardButton("🚪 Log out", callback_data=f"tk:rm:{tid}")])
        else:
            lines.append(f"➖ <b>{k['name']}</b> — not logged in · {k['icon']} {k['what']}")
            rows.append([InlineKeyboardButton(f"🔑 Log in to {k['name']}", callback_data=f"tk:add:{tid}")])
    others = [c for c in conf if c.get("type") in PRIVATE_TYPES and c["id"] not in KNOWN]
    if others:
        lines += ["", "<b>Other private trackers in Jackett</b>"]
        for c in others:
            err = _clean(c.get("last_error") or "", 120)
            lines.append(f"{'⚠️' if err else '✅'} {html.escape(c.get('name') or c['id'])}"
                         + (f" — <i>{html.escape(err)}</i>" if err else ""))
            rows.append([InlineKeyboardButton(f"🧪 {(c.get('name') or c['id'])[:20]}", callback_data=f"tk:test:{c['id']}"),
                         InlineKeyboardButton("🚪 Log out", callback_data=f"tk:rm:{c['id']}")])
    lines += ["",
              "🔎 <code>/dl</code> searches every logged-in tracker automatically "
              "(🔐 marks their results).",
              "🎧 <code>/ab &lt;title&gt;</code> searches audiobooks."]
    if not torrent.DL_PRIVATE_TRACKERS:
        lines.append("⚠️ <i>DL_PRIVATE_TRACKERS=off — /dl ignores private trackers.</i>")
    if note:
        lines += ["", note]
    rows.append([InlineKeyboardButton("➕ Other private tracker", callback_data="tk:other"),
                 InlineKeyboardButton("🔄 Refresh", callback_data="tk:open")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def _flow_view(flow: dict, extra: str = "") -> tuple[str, InlineKeyboardMarkup]:
    name = flow.get("name") or "a tracker"
    if flow["step"] == "id":
        text = ("➕ <b>Another private tracker</b>\n\n"
                "Send its name or Jackett id (e.g. <code>iptorrents</code>, "
                "<code>filelist</code>, <code>bibliotik</code>).")
        kb = [[InlineKeyboardButton("❌ Cancel", callback_data="tk:cancel")]]
    else:
        f = flow["fields"][flow["i"]]
        ask = FIELD_PROMPTS.get(f["id"]) or f"✏️ Send <b>{html.escape(f['name'])}</b>" + (
            " — or tap ⏭ Skip" if f["optional"] else "")
        text = (f"🔑 <b>Log in to {html.escape(name)}</b> · step {flow['i'] + 1}/{len(flow['fields'])}\n\n"
                + (flow.get("help") + "\n\n" if flow.get("help") else "") + ask
                + "\n\n<i>🧹 Your message is deleted as soon as I read it.</i>")
        kb = [([InlineKeyboardButton("⏭ Skip", callback_data="tk:skip")] if f["optional"] else [])
              + [InlineKeyboardButton("❌ Cancel", callback_data="tk:cancel")]]
    if extra:
        text += f"\n\n{extra}"
    return text, InlineKeyboardMarkup(kb)


async def _show(bot, flow: dict, text: str, kb) -> None:
    """Edit the flow's prompt message (or send a new one if it's gone)."""
    try:
        await bot.edit_message_text(text, chat_id=flow["chat_id"], message_id=flow["message_id"],
                                    parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
        return
    except BadRequest as e:
        if "not modified" in str(e).lower():
            return
    except TelegramError:
        pass
    m = await bot.send_message(flow["chat_id"], text, parse_mode="HTML", reply_markup=kb,
                               disable_web_page_preview=True)
    flow["message_id"] = m.message_id


async def _start_login(bot, context, flow: dict, tid: str) -> None:
    await _show(bot, flow, f"⏳ Opening the {html.escape(_label(tid))} login…", None)
    try:
        cfg = await asyncio.to_thread(admin().get_config, tid)
    except JackettAdminError as e:
        context.user_data.pop(FLOW_KEY, None)
        text, kb = await render_panel(f"❌ {html.escape(str(e))}")
        await _show(bot, flow, text, kb)
        return
    flow.update(step="field", id=tid, cfg=cfg, fields=login_fields(tid, cfg), i=0, values={},
                help=site_help(tid, cfg), ts=time.time())
    if not flow.get("name"):
        flow["name"] = _label(tid)
    if not flow["fields"]:
        await _finish(bot, context, flow)
        return
    await _show(bot, flow, *_flow_view(flow))


async def _finish(bot, context, flow: dict) -> None:
    name = flow.get("name") or flow["id"]
    await _show(bot, flow, f"⏳ Logging in to <b>{html.escape(name)}</b> through Jackett…", None)
    try:
        ok, err = await asyncio.to_thread(save_login, flow["id"], flow["cfg"], flow["values"])
    except JackettAdminError as e:
        ok, err = False, str(e)
    tid = flow["id"]
    context.user_data.pop(FLOW_KEY, None)
    flow["values"].clear()
    if ok:
        print(f"[trackers] logged in to {tid}")
        note = (f"✅ <b>Logged in to {html.escape(name)}.</b> /dl will search it from now on"
                + (" · try <code>/ab &lt;title&gt;</code> for audiobooks" if tid == "booktracker" else "") + ".")
        text, kb = await render_panel(note)
        await _show(bot, flow, text, kb)
        return
    print(f"[trackers] login to {tid} failed: {err}")
    text = f"❌ <b>{html.escape(name)} login failed</b>\n\n<code>{html.escape(err[:300])}</code>"
    if tid == "booktracker":
        text += ("\n\n<i>A bkt_id only works from the IP (or ASN) it was created for — "
                 "make the session for your Pi's internet connection.</i>")
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔁 Try again", callback_data=f"tk:add:{tid}"),
                                InlineKeyboardButton("⬅️ Trackers", callback_data="tk:open")]])
    await _show(bot, flow, text, kb)


async def _advance(bot, context, flow: dict, value: str) -> None:
    f = flow["fields"][flow["i"]]
    if not value and not f["optional"]:
        await _show(bot, flow, *_flow_view(flow, f"⚠️ {html.escape(f['name'])} can't be empty."))
        return
    flow["values"][f["id"]] = value
    flow["i"] += 1
    flow["ts"] = time.time()
    if flow["i"] >= len(flow["fields"]):
        await _finish(bot, context, flow)
    else:
        await _show(bot, flow, *_flow_view(flow))


async def trackers_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_owner(update):
        return
    if context.args and context.args[0].lower() in ("cancel", "stop"):
        context.user_data.pop(FLOW_KEY, None)
    text, kb = await render_panel()
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Runs before gsbot2's text handler (group -1). Only consumes messages
    while a login is in progress for this user/chat."""
    flow = context.user_data.get(FLOW_KEY)
    msg = update.message
    if not flow or msg is None or not _is_owner(update) or msg.chat_id != flow.get("chat_id"):
        return
    value = (msg.text or "").strip()
    if flow.get("step") == "field" and flow["i"] >= len(flow.get("fields") or []):
        # login is being saved right now — still hide whatever was typed
        if fixer is not None:
            fixer.add_secret(value)
        try:
            await msg.delete()
        except TelegramError:
            pass
        raise ApplicationHandlerStop
    secret = flow.get("step") == "field" and flow["fields"][flow["i"]]["secret"]
    if secret and fixer is not None:
        fixer.add_secret(value)  # before anything can log it
    try:
        await msg.delete()
    except TelegramError:
        if secret:
            await context.bot.send_message(msg.chat_id, "⚠️ I couldn't delete your message — "
                                                        "please delete it yourself.")
    if time.time() - flow.get("ts", 0) > FLOW_TTL:
        context.user_data.pop(FLOW_KEY, None)
        text, kb = await render_panel("⌛ That login timed out — start again.")
        await _show(context.bot, flow, text, kb)
        raise ApplicationHandlerStop
    if flow["step"] == "id":
        try:
            found, close = await asyncio.to_thread(find_indexer, value)
        except JackettAdminError as e:
            await _show(context.bot, flow, *_flow_view(flow, f"❌ {html.escape(str(e))}"))
            raise ApplicationHandlerStop
        if not found:
            hint = (" Did you mean: " + ", ".join(f"<code>{html.escape(c)}</code>" for c in close) + "?") if close else ""
            await _show(context.bot, flow, *_flow_view(
                flow, f"🤷 Jackett has no tracker called <b>{html.escape(value[:40])}</b>.{hint}"))
            raise ApplicationHandlerStop
        flow["name"] = found.get("name") or found["id"]
        await _start_login(context.bot, context, flow, found["id"])
        raise ApplicationHandlerStop
    await _advance(context.bot, context, flow, value)
    raise ApplicationHandlerStop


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
    chat_id, message_id = query.message.chat_id, query.message.message_id
    here = {"chat_id": chat_id, "message_id": message_id}

    if action == "add" and arg:
        flow = dict(here, step="field", name=_label(arg), ts=time.time())
        context.user_data[FLOW_KEY] = flow
        await _start_login(context.bot, context, flow, arg)
        return
    if action == "other":
        flow = dict(here, step="id", ts=time.time())
        context.user_data[FLOW_KEY] = flow
        await _show(context.bot, flow, *_flow_view(flow))
        return
    if action == "skip":
        flow = context.user_data.get(FLOW_KEY)
        if flow and flow.get("step") == "field" and flow["fields"][flow["i"]]["optional"]:
            flow.update(here)
            await _advance(context.bot, context, flow, "")
        return
    note = ""
    if action == "cancel":
        context.user_data.pop(FLOW_KEY, None)
        note = "Cancelled — nothing was changed."
    elif action == "test" and arg:
        await _show(context.bot, here, f"🧪 Testing <b>{html.escape(_label(arg))}</b>…", None)
        try:
            ok, err = await asyncio.to_thread(admin().test, arg)
        except JackettAdminError as e:
            ok, err = False, str(e)
        note = (f"✅ <b>{html.escape(_label(arg))}</b> works — search answered." if ok else
                f"❌ <b>{html.escape(_label(arg))}</b>: <code>{html.escape(err[:250])}</code>\n"
                "<i>Tap 🔑 Re-login if the login expired.</i>")
    elif action == "rm" and arg:
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("🚪 Yes, log out", callback_data=f"tk:RM:{arg}"),
                                    InlineKeyboardButton("↩️ No", callback_data="tk:open")]])
        await _show(context.bot, here, f"🚪 Log out of <b>{html.escape(_label(arg))}</b>?\n\n"
                                       "Jackett forgets the login and /dl stops searching it. "
                                       "Downloads already in qBittorrent keep going.", kb)
        return
    elif action == "RM" and arg:
        try:
            ok, err = await asyncio.to_thread(admin().delete, arg)
        except JackettAdminError as e:
            ok, err = False, str(e)
        if ok:
            await asyncio.to_thread(torrent.refresh_configured_indexers, True)
            print(f"[trackers] logged out of {arg}")
        note = (f"🚪 Logged out of <b>{html.escape(_label(arg))}</b>." if ok
                else f"❌ Couldn't log out: <code>{html.escape(err[:200])}</code>")
    text, kb = await render_panel(note)
    await _show(context.bot, here, text, kb)


def register(app) -> None:
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text), group=-1)
    app.add_handler(CallbackQueryHandler(on_callback, pattern=r"^tk:"))
    app.add_handler(CommandHandler(["trackers", "tracker"], trackers_cmd))
    print(f"✅ Private trackers registered  (/trackers · admin password set: {bool(JACKETT_ADMIN_PASSWORD)})")
