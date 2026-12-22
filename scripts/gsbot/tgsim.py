#!/usr/bin/env python3
"""
🧪 tgsim.py — chat with the bot without Telegram
=================================================
Runs the real bot (gsbot2.build_app(): every handler, same order) against a fake
Telegram that lives in this process. You give it a list of steps, it prints the
conversation: what the bot sent, edited, deleted, and every button.

    python3 tgsim.py /start "tap:Downloads" "expect:Seeding"
    python3 tgsim.py --file steps.txt          # one step per line, # = comment
    python3 tgsim.py --crawl 300               # press every button once, report what breaks

Steps
    /status, hello …      a message from the owner (anything that isn't a step below)
    tap:Label             press the newest button whose label is, or contains, Label
    cb:data               press a button by its callback data
    location:32.08,34.78  share a location
    as:12345              the next steps come from this user id (as:owner switches back)
    wait:2                wait 2 seconds
    expect:text           fail unless the bot's reply to the last step contains text
    expect-not:text       fail if it does

The fake Telegram applies Telegram's own rules, so a reply the real one would refuse
shows up as "Telegram would reject" and the run exits 1: text over 4096 characters,
empty text, HTML it can't parse, callback data over 64 bytes, buttons without a
label… An exception in a handler fails the run too.

Safe by design
    • The bot's code is copied to a temp folder and imported from there, so the real
      .env is never read and no state file next to the live bot is touched.
    • Settings named in .env.example are removed from the environment first.
    • Demo mode (/demo) is on unless you pass --real, so handlers show mock data and
      never reach Docker, qBittorrent or the network. --real runs the real handlers
      with empty settings: fine on a PC or in CI, don't use it on the Pi.
    • Nothing is sent to Telegram. Background jobs (alerts, monitors) don't run.
"""
from __future__ import annotations

import argparse
import asyncio
import html
import json
import os
import re
import shutil
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
OWNER = 1000001                     # the simulated owner's user id (and private chat id)
BOT_USER = {"id": 424242, "is_bot": True, "first_name": "gsbot (sim)", "username": "gsbot_sim_bot"}

# ── Telegram's limits ─────────────────────────────────────────────────────────
MAX_TEXT, MAX_CAPTION, MAX_CB_BYTES, MAX_TOAST, MAX_BUTTONS = 4096, 1024, 64, 200, 100
# tags Telegram's HTML parse mode accepts
HTML_TAGS = {"b", "strong", "i", "em", "u", "ins", "s", "strike", "del", "span", "tg-spoiler",
             "a", "tg-emoji", "code", "pre", "blockquote"}
_TAG_RE = re.compile(r"<(/?)([A-Za-z0-9-]*)([^<>]*)>")


class Reject(Exception):
    """What Telegram would answer with HTTP 400."""


def render_html(text: str) -> str:
    """Telegram-HTML → the plain text the user sees. Raises Reject like Telegram's parser."""
    out, stack, pos = [], [], 0
    while True:
        lt = text.find("<", pos)
        if lt < 0:
            out.append(text[pos:])
            break
        out.append(text[pos:lt])
        m = _TAG_RE.match(text, lt)
        offset = len(text[:lt].encode("utf-8"))
        if not m:
            raise Reject(f"can't parse entities: Unclosed start tag at byte offset {offset}")
        closing, tag, _attrs = m.group(1), m.group(2).lower(), m.group(3)
        if tag not in HTML_TAGS:
            kind = "end" if closing else "start"
            raise Reject(f"can't parse entities: Unsupported {kind} tag \"{tag}\" at byte offset {offset}")
        if closing:
            if not stack:
                raise Reject(f"can't parse entities: Unexpected end tag at byte offset {offset}")
            if stack[-1] != tag:
                raise Reject(f"can't parse entities: Unmatched end tag at byte offset {offset}, "
                             f"expected \"</{stack[-1]}>\", found \"</{tag}>\"")
            stack.pop()
        else:
            stack.append(tag)
        pos = m.end()
    if stack:
        raise Reject(f"can't parse entities: Can't find end tag corresponding to start tag \"{stack[-1]}\"")
    return html.unescape("".join(out))


def check_markup(markup) -> None:
    if not markup:
        return
    rows = markup.get("inline_keyboard")
    if rows is None:
        return
    n = 0
    for row in rows:
        for b in row:
            n += 1
            label = b.get("text", "")
            if not str(label).strip():
                raise Reject("BUTTON_TEXT_EMPTY: inline keyboard button text is empty")
            data = b.get("callback_data")
            if data is not None:
                size = len(str(data).encode("utf-8"))
                if not 1 <= size <= MAX_CB_BYTES:
                    raise Reject(f"BUTTON_DATA_INVALID: callback data of button \"{label}\" is "
                                 f"{size} bytes (limit {MAX_CB_BYTES})")
            elif not any(k in b for k in ("url", "web_app", "switch_inline_query",
                                          "switch_inline_query_current_chat", "copy_text",
                                          "login_url", "pay", "callback_game")):
                raise Reject(f"button \"{label}\" has no action (no callback_data or url)")
    if n > MAX_BUTTONS:
        raise Reject(f"reply markup is too long: {n} buttons (limit {MAX_BUTTONS})")


class FakeTelegram:
    """The server side: stores messages, applies Telegram's rules, records a transcript."""

    def __init__(self):
        self.messages: dict[tuple[int, int], dict] = {}   # (chat id, message id) → message
        self.next_id = 1
        self.events: list[dict] = []                      # the transcript, in order
        self.problems: list[str] = []                     # what fails the run
        self.calls = 0

    # ── transcript ──
    def log(self, kind: str, **fields) -> dict:
        ev = {"kind": kind, **fields}
        self.events.append(ev)
        return ev

    def problem(self, text: str) -> None:
        self.problems.append(text)
        self.log("problem", text=text)

    def new_id(self) -> int:
        self.next_id += 1
        return self.next_id - 1

    # ── the Bot API ──
    def handle(self, method: str, p: dict, files: dict):
        self.calls += 1
        fn = getattr(self, "api_" + method, None)
        if fn is None:
            self.log("api", method=method, note="not modelled, answered True")
            return True
        return fn(p, files)

    def _text(self, p: dict, key: str, limit: int, allow_empty: bool = False) -> str:
        raw = p.get(key)
        raw = "" if raw is None else str(raw)
        mode = (p.get("parse_mode") or "").lower()
        shown = render_html(raw) if mode == "html" else raw
        if not shown.strip() and not allow_empty:
            raise Reject("message text is empty")
        if len(shown) > limit:
            what = "message is too long" if key == "text" else "message caption is too long"
            raise Reject(f"{what}: {len(shown)} characters (limit {limit})")
        return shown

    def _store(self, chat_id: int, shown: str, p: dict, extra: dict | None = None) -> dict:
        msg = {"message_id": self.new_id(), "date": int(time.time()),
               "chat": {"id": chat_id, "type": "private", "first_name": "Owner"},
               "from": BOT_USER}
        msg.update(extra or {})
        msg["caption" if extra else "text"] = shown
        if not shown:
            msg.pop("caption", None)
        markup = p.get("reply_markup")
        if markup and "inline_keyboard" in markup:
            msg["reply_markup"] = markup
        self.messages[(chat_id, msg["message_id"])] = msg
        msg["_raw"] = str(p.get("text") or p.get("caption") or "")
        msg["_markup"] = markup
        return msg

    @staticmethod
    def _public(msg: dict) -> dict:
        return {k: v for k, v in msg.items() if not k.startswith("_")}

    def _find(self, p: dict) -> dict:
        key = (int(p["chat_id"]), int(p.get("message_id") or 0))
        msg = self.messages.get(key)
        if msg is None:
            raise Reject("message to edit not found")
        return msg

    def api_getMe(self, p, files):
        self.calls -= 1
        return BOT_USER

    def api_sendMessage(self, p, files):
        shown = self._text(p, "text", MAX_TEXT)
        check_markup(p.get("reply_markup"))
        msg = self._store(int(p["chat_id"]), shown, p)
        self.log("send", chat=int(p["chat_id"]), id=msg["message_id"], text=shown, raw=msg["_raw"],
                 markup=p.get("reply_markup"))
        return self._public(msg)

    def _send_file(self, kind: str, p: dict, files: dict):
        shown = self._text(p, "caption", MAX_CAPTION, allow_empty=True)
        check_markup(p.get("reply_markup"))
        name = next((f[0] for f in files.values() if f and f[0]), None) or str(p.get(kind, ""))
        size = next((len(f[1]) for f in files.values() if f and len(f) > 1), 0)
        extra = ({"photo": [{"file_id": "sim-photo", "file_unique_id": "sim", "width": 1, "height": 1}]}
                 if kind == "photo" else
                 {"document": {"file_id": "sim-doc", "file_unique_id": "sim", "file_name": name}})
        msg = self._store(int(p["chat_id"]), shown, p, extra)
        self.log("send", chat=int(p["chat_id"]), id=msg["message_id"], text=shown, raw=msg["_raw"],
                 markup=p.get("reply_markup"), file=f"{kind}: {name} ({size} bytes)")
        return self._public(msg)

    def api_sendPhoto(self, p, files):
        return self._send_file("photo", p, files)

    def api_sendDocument(self, p, files):
        return self._send_file("document", p, files)

    def api_editMessageText(self, p, files):
        shown = self._text(p, "text", MAX_TEXT)
        check_markup(p.get("reply_markup"))
        msg = self._find(p)
        if msg["_raw"] == str(p.get("text")) and (msg["_markup"] or None) == (p.get("reply_markup") or None):
            self.log("note", text=f"edit of #{msg['message_id']} changed nothing "
                                  "(Telegram answers 'message is not modified')")
            raise Reject("message is not modified: specified new message content and reply markup "
                         "are exactly the same as a current content and reply markup of the message")
        msg["text"], msg["_raw"], msg["_markup"] = shown, str(p.get("text")), p.get("reply_markup")
        msg.pop("reply_markup", None)
        if p.get("reply_markup"):
            msg["reply_markup"] = p["reply_markup"]
        msg["edit_date"] = int(time.time())
        self.log("edit", chat=int(p["chat_id"]), id=msg["message_id"], text=shown, raw=msg["_raw"],
                 markup=p.get("reply_markup"))
        return self._public(msg)

    def api_editMessageReplyMarkup(self, p, files):
        check_markup(p.get("reply_markup"))
        msg = self._find(p)
        if (msg["_markup"] or None) == (p.get("reply_markup") or None):
            self.log("note", text=f"edit of #{msg['message_id']} changed nothing "
                                  "(Telegram answers 'message is not modified')")
            raise Reject("message is not modified")
        msg["_markup"] = p.get("reply_markup")
        msg.pop("reply_markup", None)
        if p.get("reply_markup"):
            msg["reply_markup"] = p["reply_markup"]
        self.log("edit", chat=int(p["chat_id"]), id=msg["message_id"], text=None, raw=None,
                 markup=p.get("reply_markup"))
        return self._public(msg)

    def api_deleteMessage(self, p, files):
        key = (int(p["chat_id"]), int(p["message_id"]))
        if key not in self.messages:
            raise Reject("message to delete not found")
        del self.messages[key]
        self.log("delete", chat=key[0], id=key[1])
        return True

    def api_answerCallbackQuery(self, p, files):
        text = str(p.get("text") or "")
        if len(text) > MAX_TOAST:
            raise Reject(f"MESSAGE_TOO_LONG: callback answer is {len(text)} characters (limit {MAX_TOAST})")
        if text:
            self.log("toast", text=text, alert=bool(p.get("show_alert")))
        return True

    def api_sendChatAction(self, p, files):
        self.calls -= 1          # "typing…" is not a reply
        return True

    def api_setMyCommands(self, p, files):
        cmds = p.get("commands") or []
        for c in cmds:
            if not re.fullmatch(r"[a-z0-9_]{1,32}", str(c.get("command", ""))):
                raise Reject(f"BOT_COMMAND_INVALID: \"{c.get('command')}\"")
            if not 1 <= len(str(c.get("description", ""))) <= 256:
                raise Reject(f"BOT_COMMAND_DESCRIPTION_INVALID for /{c.get('command')}")
        if len(cmds) > 100:
            raise Reject(f"BOT_COMMANDS_TOO_MUCH: {len(cmds)} commands (limit 100)")
        self.log("api", method="setMyCommands", note=f"{len(cmds)} commands")
        return True

    # ── buttons the user can press ──
    def buttons(self, chat_id: int):
        """(message, label, callback data) for every inline button, newest message first."""
        for (chat, _mid), msg in sorted(self.messages.items(), key=lambda kv: -kv[0][1]):
            if chat != chat_id:
                continue
            for row in (msg.get("reply_markup") or {}).get("inline_keyboard", []):
                for b in row:
                    if b.get("callback_data") is not None:
                        yield msg, str(b.get("text", "")), str(b["callback_data"])


def make_request(server: FakeTelegram):
    from telegram.request import BaseRequest

    class FakeRequest(BaseRequest):
        @property
        def read_timeout(self):
            return 5.0

        async def initialize(self) -> None:
            pass

        async def shutdown(self) -> None:
            pass

        async def do_request(self, url, method, request_data=None, *args, **kwargs):
            name = url.rsplit("/", 1)[-1]
            params = dict(request_data.parameters) if request_data else {}
            files = dict(request_data.multipart_data or {}) if request_data and request_data.contains_files else {}
            try:
                result = server.handle(name, params, files)
            except Reject as e:
                desc = f"Bad Request: {e}"
                if "not modified" not in desc:
                    server.problem(f"Telegram would reject {name}: {e}")
                return 400, json.dumps({"ok": False, "error_code": 400, "description": desc}).encode()
            return 200, json.dumps({"ok": True, "result": result}).encode()

    return FakeRequest()


# ── the user side ─────────────────────────────────────────────────────────────
class Chat:
    def __init__(self, app, server: FakeTelegram, settle: float, timeout: float):
        self.app, self.server = app, server
        self.user_id = OWNER
        self.settle, self.timeout = settle, timeout
        self.mark = 0                 # index into server.events where the last step's replies start
        self._update_id = 1
        self._idle_tasks: set = set()

    def _user(self) -> dict:
        return {"id": self.user_id, "is_bot": False, "first_name": "Owner" if self.user_id == OWNER else "Stranger"}

    def _chat(self) -> dict:
        return {"id": self.user_id, "type": "private", "first_name": self._user()["first_name"]}

    async def _feed(self, payload: dict) -> None:
        from telegram import Update
        self.mark = len(self.server.events)
        payload["update_id"] = self._update_id
        self._update_id += 1
        await self.app.process_update(Update.de_json(payload, self.app.bot))
        await self._quiet()

    async def _quiet(self) -> None:
        """Wait until the bot has stopped answering (handlers may leave tasks running)."""
        start = time.monotonic()
        last_calls, last_change = self.server.calls, time.monotonic()
        while time.monotonic() - start < self.timeout:
            await asyncio.sleep(0.02)
            now = time.monotonic()
            if self.server.calls != last_calls:
                last_calls, last_change = self.server.calls, now
            busy = [t for t in asyncio.all_tasks()
                    if t is not asyncio.current_task() and not t.done() and t not in self._idle_tasks]
            if not busy and now - last_change >= 0.04:
                return
            if busy and now - last_change >= self.settle:
                self._idle_tasks.update(busy)       # long-running background work: stop waiting for it
                return
        self.server.log("note", text=f"still busy after {self.timeout:.0f}s, moved on")

    async def say(self, text: str) -> None:
        self.server.log("user", text=text, user=self.user_id)
        msg = {"message_id": self.server.new_id(), "date": int(time.time()), "chat": self._chat(),
               "from": self._user(), "text": text}
        m = re.match(r"/[A-Za-z0-9_@]+", text)
        if m:
            msg["entities"] = [{"type": "bot_command", "offset": 0, "length": m.end()}]
        await self._feed({"message": msg})

    async def location(self, lat: float, lon: float) -> None:
        self.server.log("user", text=f"📍 location {lat},{lon}", user=self.user_id)
        await self._feed({"message": {"message_id": self.server.new_id(), "date": int(time.time()),
                                      "chat": self._chat(), "from": self._user(),
                                      "location": {"latitude": lat, "longitude": lon}}})

    async def press(self, msg: dict, label: str, data: str) -> None:
        self.server.log("user", text=f"tap [{label}]", data=data, user=self.user_id, on=msg["message_id"])
        await self._feed({"callback_query": {
            "id": str(self._update_id), "from": self._user(), "chat_instance": "sim",
            "message": FakeTelegram._public(msg), "data": data}})

    def find_button(self, want: str, by_data: bool = False):
        buttons = list(self.server.buttons(self.user_id))
        if by_data:
            return next((b for b in buttons if b[2] == want), None)
        w = want.strip().lower()
        return (next((b for b in buttons if b[1].strip().lower() == w), None)
                or next((b for b in buttons if w in b[1].lower()), None))

    def reply_text(self) -> str:
        """Everything the bot showed since the last user step: texts, toasts, button labels."""
        parts = []
        for ev in self.server.events[self.mark:]:
            if ev["kind"] in ("send", "edit", "toast"):
                parts.append(ev.get("text") or "")
                for row in (ev.get("markup") or {}).get("inline_keyboard", []) or []:
                    parts.extend(str(b.get("text", "")) for b in row)
                for row in (ev.get("markup") or {}).get("keyboard", []) or []:
                    parts.extend(str(b.get("text", b) if isinstance(b, dict) else b) for b in row)
        return "\n".join(parts)

    async def step(self, step: str) -> None:
        s = step.strip()
        head, _, arg = s.partition(":")
        head = head.lower()
        if head == "tap" or head == "cb":
            hit = self.find_button(arg, by_data=(head == "cb"))
            if not hit:
                have = ", ".join(f"[{b[1]}]" for b in list(self.server.buttons(self.user_id))[:30]) or "none"
                self.server.problem(f"step '{s}': no such button. Buttons on screen: {have}")
                return
            await self.press(*hit)
        elif head == "location" and re.fullmatch(r"\s*-?[\d.]+\s*,\s*-?[\d.]+\s*", arg):
            lat, lon = (float(x) for x in arg.split(","))
            await self.location(lat, lon)
        elif head == "as" and re.fullmatch(r"\s*(owner|\d+)\s*", arg):
            self.user_id = OWNER if arg.strip() == "owner" else int(arg)
            self.server.log("note", text=f"now writing as user {self.user_id}"
                                         + (" (the owner)" if self.user_id == OWNER else " (not the owner)"))
        elif head == "wait" and re.fullmatch(r"\s*[\d.]+\s*", arg):
            await asyncio.sleep(float(arg))
            await self._quiet()
        elif head in ("expect", "expect-not"):
            found = arg.strip().lower() in self.reply_text().lower()
            if found == (head == "expect"):
                self.server.log("note", text=f"✔ {s}")
            else:
                self.server.problem(f"{s}: " + ("not in the bot's reply" if head == "expect" else "is in the bot's reply"))
        else:
            await self.say(s)
            if len(self.server.events) == self.mark:
                self.server.log("note", text="(the bot did not answer)")

    async def crawl(self, limit: int, skip: re.Pattern | None, home: str, demo) -> int:
        """Press every button once. Returns how many were pressed."""
        seen: set[str] = set()
        pressed = 0
        went_home = False
        while pressed < limit:
            if demo is not None and not demo.is_on(self.user_id):
                await self.say("/demo")                 # a button left demo mode: back in before anything else
            pick = next((b for b in self.server.buttons(self.user_id)
                         if b[2] not in seen and not (skip and (skip.search(b[1]) or skip.search(b[2])))), None)
            if pick is None:
                if went_home:
                    break
                went_home = True
                await self.say(home)
                continue
            went_home = False
            seen.add(pick[2])
            pressed += 1
            await self.press(*pick)
        return pressed


# ── printing ──────────────────────────────────────────────────────────────────
def _keyboard_lines(markup) -> list[str]:
    lines = []
    for row in (markup or {}).get("inline_keyboard", []) or []:
        lines.append("   " + " ".join(f"[{b.get('text', '')}]" for b in row))
    for row in (markup or {}).get("keyboard", []) or []:
        lines.append("   " + " ".join(f"⟦{b.get('text', b) if isinstance(b, dict) else b}⟧" for b in row))
    return lines


def format_events(events: list[dict], raw: bool = False, show_data: bool = False) -> str:
    out = []
    for ev in events:
        k = ev["kind"]
        if k == "user":
            extra = f"   ({ev['data']})" if ev.get("data") and show_data else ""
            out.append(f"\n👤 {ev['text']}{extra}")
        elif k in ("send", "edit"):
            head = f"🤖 #{ev['id']}" + (" (edited)" if k == "edit" else "")
            if ev.get("file"):
                head += f"  📎 {ev['file']}"
            body = (ev.get("raw") if raw else ev.get("text"))
            if body is None:
                out.append(head + " buttons changed")
            else:
                lines = body.split("\n")
                out.append(f"{head} {lines[0]}")
                out.extend("   " + ln for ln in lines[1:])
            if show_data:
                for row in (ev.get("markup") or {}).get("inline_keyboard", []) or []:
                    out.append("   " + " ".join(f"[{b.get('text', '')} → {b.get('callback_data', b.get('url', ''))}]"
                                                for b in row))
            else:
                out.extend(_keyboard_lines(ev.get("markup")))
        elif k == "delete":
            out.append(f"🤖 deleted #{ev['id']}")
        elif k == "toast":
            out.append(f"🤖 {'alert' if ev.get('alert') else 'toast'}: {ev['text']}")
        elif k == "problem":
            out.append(f"❌ {ev['text']}")
        elif k == "note":
            out.append(f"   · {ev['text']}")
        elif k == "api":
            out.append(f"   · {ev['method']}: {ev['note']}")
    return "\n".join(out).lstrip("\n")


# ── set-up: an isolated copy of the bot ───────────────────────────────────────
def _scrub_env() -> None:
    """Drop every setting .env.example names, so nothing real leaks into the run."""
    try:
        with open(os.path.join(HERE, ".env.example"), encoding="utf-8") as fh:
            for line in fh:
                m = re.match(r"\s*#?\s*([A-Z][A-Z0-9_]+)=", line)
                if m:
                    os.environ.pop(m.group(1), None)
    except OSError:
        pass
    os.environ["TELEGRAM_BOT_TOKEN"] = "123456:tgsim-not-a-real-token"
    os.environ["TELEGRAM_ALLOWED_USER_ID"] = str(OWNER)


def _sandbox() -> str:
    """Copy the bot's code (no .env, no state files) to a temp folder and import from there."""
    box = tempfile.mkdtemp(prefix="tgsim-")
    for name in os.listdir(HERE):
        if name.endswith(".py") or name == "keys_inventory.json":
            shutil.copy2(os.path.join(HERE, name), os.path.join(box, name))
    sys.path[:] = [p for p in sys.path if os.path.abspath(p or os.getcwd()) != HERE]
    sys.path.insert(0, box)
    os.chdir(box)
    return box


async def run(steps: list[str], *, real: bool = False, crawl: int = 0, skip: str = "", home: str = "/menu",
              settle: float = 1.0, timeout: float = 20.0, quiet_bot: bool = True) -> FakeTelegram:
    """Run the steps against a fresh bot. Call only after _scrub_env() and _sandbox()."""
    import contextlib
    import io

    import warnings
    # handlers start tasks with Application.create_task; the app isn't "running" here, and that's fine
    warnings.filterwarnings("ignore", message="Tasks created via")

    server = FakeTelegram()
    chatter = io.StringIO()            # the bot's own print()s (start-up lines, debug)
    with contextlib.redirect_stdout(chatter if quiet_bot else sys.stdout):
        import demo
        import gsbot2
        from telegram.error import TelegramError

        req = make_request(server)
        app = gsbot2.build_app(demo.DemoAwareBot(os.environ["TELEGRAM_BOT_TOKEN"], request=req,
                                                 get_updates_request=req))

        async def on_error(update, context):
            err = context.error
            if not isinstance(err, TelegramError):
                tb = err.__traceback__
                while tb is not None and tb.tb_next is not None:
                    tb = tb.tb_next
                where = (f" at {os.path.basename(tb.tb_frame.f_code.co_filename)}:{tb.tb_lineno}" if tb else "")
                server.problem(f"handler crashed: {type(err).__name__}: {err}{where}")
        app.add_error_handler(on_error)

        await app.initialize()
        chat = Chat(app, server, settle, timeout)
        chat._idle_tasks = {t for t in asyncio.all_tasks() if t is not asyncio.current_task()}
        try:
            if not real:
                await chat.say("/demo")
                if not demo.is_on(OWNER):
                    server.problem("demo mode did not turn on; stopping before any real handler runs")
                    return server
            for s in steps:
                if s.strip() and not s.lstrip().startswith("#"):
                    await chat.step(s)
            if crawl:
                rx = re.compile(skip, re.I) if skip else None
                n = await chat.crawl(crawl, rx, home, None if real else demo)
                server.log("note", text=f"crawl: pressed {n} different buttons")
        finally:
            for t in asyncio.all_tasks():
                if t is not asyncio.current_task() and not t.done():
                    t.cancel()
            with contextlib.suppress(Exception):
                await app.shutdown()
    return server


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Chat with the bot without Telegram (see the top of this file).")
    ap.add_argument("steps", nargs="*", help="messages and steps, in order")
    ap.add_argument("--file", help="read steps from a file, one per line")
    ap.add_argument("--real", action="store_true", help="don't turn demo mode on: run the real handlers (not on the Pi)")
    ap.add_argument("--crawl", type=int, default=0, metavar="N", help="after the steps, press up to N different buttons")
    ap.add_argument("--skip", default="", metavar="REGEX", help="crawl: never press buttons whose label or data match")
    ap.add_argument("--home", default="/menu", help="crawl: command sent when no new button is on screen (default /menu)")
    ap.add_argument("--raw", action="store_true", help="show the HTML the bot sent, not the rendered text")
    ap.add_argument("--data", action="store_true", help="show each button's callback data")
    ap.add_argument("--json", action="store_true", help="print the transcript as JSON")
    ap.add_argument("--problems-only", action="store_true", help="print only what failed, with the step before it")
    ap.add_argument("--bot-output", action="store_true", help="also show what the bot itself prints")
    ap.add_argument("--settle", type=float, default=1.0, help="seconds without a reply before moving on (default 1)")
    ap.add_argument("--timeout", type=float, default=20.0, help="longest wait for one step (default 20)")
    args = ap.parse_args(argv)

    steps = list(args.steps)
    if args.file:
        with open(args.file, encoding="utf-8") as fh:
            steps = [ln.rstrip("\n") for ln in fh] + steps
    if not steps and not args.crawl:
        ap.error("give at least one step, --file or --crawl")

    _scrub_env()
    box = _sandbox()
    try:
        server = asyncio.run(run(steps, real=args.real, crawl=args.crawl, skip=args.skip, home=args.home,
                                 settle=args.settle, timeout=args.timeout, quiet_bot=not args.bot_output))
    finally:
        os.chdir(HERE)
        shutil.rmtree(box, ignore_errors=True)

    events = server.events
    if args.problems_only:
        keep, last_user = [], None
        for ev in events:
            if ev["kind"] == "user":
                last_user = ev
            elif ev["kind"] == "problem":
                if last_user is not None and last_user not in keep:
                    keep.append(last_user)
                keep.append(ev)
        events = keep
    if args.json:
        print(json.dumps({"ok": not server.problems, "problems": server.problems, "events": events},
                         ensure_ascii=False, indent=1))
    else:
        if events:
            print(format_events(events, raw=args.raw, show_data=args.data))
        print(f"\n{'❌' if server.problems else '✅'} {len(server.problems)} problem(s), "
              f"{sum(1 for e in server.events if e['kind'] == 'user')} step(s) sent, "
              f"{sum(1 for e in server.events if e['kind'] in ('send', 'edit'))} bot message(s)")
    return 1 if server.problems else 0


if __name__ == "__main__":
    sys.exit(main())
