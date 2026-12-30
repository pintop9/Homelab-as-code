"""
☁️ offsite_speed.py: a speedtest.net test on the offsite box, with a result link that ends in a number
==================================================================================================
  /speedtest offsite   (or ☁️ Offsite box under /speedtest's result)

Some tracker forms want a speedtest.net result link of the offsite box, and refuse the
speedtest.net/result/c/<long code> kind that Ookla's own command-line tool gives. The older
speedtest-cli (sivel/speedtest-cli 2.1.3, Apache 2.0) can share its result and gets back a plain
number: https://www.speedtest.net/result/<number> (and the same with .png for a picture).

How it runs: over the offsite box sync's SSH login (scripts/offsite/offsite.env, never printed), in a
temporary folder on the offsite box: it downloads that one script from GitHub, checks its SHA-256 against
the copy pinned here, runs one test with --share and deletes the folder again. Nothing is installed,
nothing stays behind, no licence is accepted for you, and nothing runs on a timer.

Its speeds come from a Python test, so on a very fast offsite box they're lower than Ookla's own app
shows; the link is a real speedtest.net result all the same.

Env (optional)
  OFFSITE_SPEEDTEST_SECONDS   time limit for the whole test on the offsite box (default 180)

Callback prefix "sbs:"
"""
from __future__ import annotations

import asyncio
import html
import importlib.util
import json
import os
import re

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest
from telegram.ext import CallbackQueryHandler, ContextTypes

HERE = os.path.dirname(os.path.abspath(__file__))
OFFSITE_DIR = os.path.join(HERE, "..", "offsite")
OFFSITE_ENV = (os.environ.get("OFFSITE_ENV") or os.path.join(OFFSITE_DIR, "offsite.env")).strip()
OWNER_ID = int((os.environ.get("TELEGRAM_ALLOWED_USER_ID") or "0").strip() or "0")
try:
    LIMIT = max(60, min(600, int(os.environ.get("OFFSITE_SPEEDTEST_SECONDS") or 180)))
except ValueError:
    LIMIT = 180

CLI_URL = "https://raw.githubusercontent.com/sivel/speedtest-cli/v2.1.3/speedtest.py"
CLI_SHA256 = "2ac0eb95d1e6f7b691acbbc63f3586ade2981cb34c2840390ff262bd09971968"
SHARE_RE = re.compile(r"^https?://www\.speedtest\.net/result/(\d{5,15})\.png$")


# =============================================================
# 🧪 the test (blocking: runs in a thread)
# =============================================================
def remote_script(limit: int = LIMIT) -> str:
    """POSIX sh for the offsite box. Prints `nocurl`, `nopython`, `fetchfail`, `badhash`, `timedout` (then the rest), or
    `result {json}` (then `stderr <last lines>` when the JSON is empty). Only constants from this
    module go into it."""
    limit = int(limit)
    return (
        "command -v curl >/dev/null 2>&1 || { echo nocurl; exit 0; }\n"
        "command -v python3 >/dev/null 2>&1 || { echo nopython; exit 0; }\n"
        'D=$(mktemp -d "${TMPDIR:-/tmp}/sbspeed.XXXXXX") || exit 1\n'
        "trap 'rm -rf \"$D\"' EXIT INT TERM\n"
        f"curl -fsSL --max-time 30 -o \"$D/st.py\" {CLI_URL} || {{ echo fetchfail; exit 0; }}\n"
        "python3 -c 'import hashlib,sys; sys.exit(hashlib.sha256(open(sys.argv[1],\"rb\").read())"
        f".hexdigest() != \"{CLI_SHA256}\")' \"$D/st.py\" || {{ echo badhash; exit 0; }}\n"
        # stdout (the JSON) and stderr apart: Python 3.12+ prints a DeprecationWarning for speedtest-cli's
        # datetime.utcnow(), which mixed into the JSON used to make the result unreadable
        f"timeout {limit} python3 -I -W ignore \"$D/st.py\" --secure --share --json >\"$D/out\" 2>\"$D/err\"\n"
        # timeout's own exit code (124), kept: through a pipe it was lost and a test that ran out of
        # time read as "gave no result"
        "RC=$?\n"
        '[ "$RC" -eq 124 ] && echo timedout\n'
        "OUT=$(tr -d '\\n' <\"$D/out\")\n"
        'echo "result $OUT"\n'
        '[ -n "$OUT" ] || echo "stderr $(tail -n 3 "$D/err" | tr -d \'\\n\' | tail -c 300)"\n'
    )


def parse(out: str) -> dict:
    """The offsite box's output → {'down', 'up' (Mbit/s), 'ping_ms', 'server', 'number', 'error'}.
    Only numbers and the server's name are kept; the link is rebuilt from the number alone."""
    res: dict = {"down": None, "up": None, "ping_ms": None, "server": "", "number": "", "error": ""}
    words = {"nocurl": "curl isn't on the offsite box", "nopython": "python3 isn't on the offsite box",
             "fetchfail": "couldn't download speedtest-cli from GitHub on the offsite box",
             "badhash": "the downloaded speedtest-cli didn't match the pinned copy, so it wasn't run",
             "timedout": f"the test ran out of time on the offsite box (OFFSITE_SPEEDTEST_SECONDS, now {LIMIT} s)"}
    lines = [x.strip() for x in (out or "").splitlines()]
    stderr = next((x[len("stderr "):] for x in lines if x.startswith("stderr ")), "")
    for line in lines:
        if line in words:
            res["error"] = words[line]
            return res
        if line != "result" and not line.startswith("result "):
            continue
        body = line[len("result"):].strip()
        d = _json_in(body)
        if d is None:
            res["error"] = _cli_error(stderr or body)
            return res
        if not isinstance(d, dict):
            res["error"] = "speedtest-cli gave no result"
            return res
        for key, name in (("download", "down"), ("upload", "up")):
            try:
                v = float(d.get(key) or 0)
                res[name] = round(v / 1e6, 1) if v > 0 else None
            except (TypeError, ValueError):
                pass
        try:
            res["ping_ms"] = round(float(d.get("ping")), 1) if d.get("ping") is not None else None
        except (TypeError, ValueError):
            pass
        srv = d.get("server") if isinstance(d.get("server"), dict) else {}
        res["server"] = ", ".join(str(srv.get(k))[:60] for k in ("sponsor", "name") if srv.get(k))
        m = SHARE_RE.match(str(d.get("share") or ""))
        if m:
            res["number"] = m.group(1)
        elif res["down"] is not None:
            res["error"] = "the test ran, but speedtest.net didn't give a result link"
        else:
            res["error"] = "speedtest-cli gave no result"
        return res
    res["error"] = "no answer from the offsite box" + (" (timed out)" if "timed out" in (out or "") else "")
    return res


def _json_in(body: str) -> dict | None:
    """The JSON object in speedtest-cli's output, also with stray text in front of it (a warning)."""
    i = body.find("{")
    if i < 0:
        return None
    try:
        d, _ = json.JSONDecoder().raw_decode(body[i:])
    except json.JSONDecodeError:
        return None
    return d if isinstance(d, dict) else None


def _cli_error(text: str) -> str:
    """speedtest-cli's own error, short and plain: its ERROR line when it has one (it never holds a
    login), never a piece of JSON."""
    t = re.sub(r"\s+", " ", text or "").strip()
    if not t:
        return "speedtest-cli gave no result"
    # the HTTP error itself, not any "403" (a traceback's line 1403, a temp folder's random name)
    if re.search(r"\b403\b[: ]*Forbidden|HTTP Error 403\b|\bForbidden\b", t):
        return "speedtest.net refused the test (403)"
    m = re.search(r"ERROR: (.+)$", t)
    if m:
        t = m.group(1)
    elif "{" in t:
        return "speedtest-cli's answer couldn't be read"
    return "speedtest-cli: " + t[-160:]


def links(number: str) -> tuple[str, str]:
    return (f"https://www.speedtest.net/result/{number}", f"https://www.speedtest.net/result/{number}.png")


def _sync():
    """(offsite_sync module, Config) or None when the offsite box's SSH login isn't set up."""
    try:
        import features
        if not features.on("offsite"):
            return None
    except Exception:  # noqa: BLE001 — no 🎛 Features: treat as on
        pass
    script = os.path.join(OFFSITE_DIR, "offsite_sync.py")
    if not (os.path.exists(script) and os.path.exists(OFFSITE_ENV)):
        return None
    spec = importlib.util.spec_from_file_location("offsite_sync", script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    cfg = mod.Config(OFFSITE_ENV)
    if not (cfg.ssh_host and cfg.ssh_user):
        return None
    return mod, cfg


def run_test() -> dict:
    sb = _sync()
    if not sb:
        return {"error": "the offsite box's SSH login isn't set up here (scripts/offsite/offsite.env)"}
    mod, cfg = sb
    rc, out = mod.ssh_run(cfg, remote_script(), timeout=LIMIT + 60)
    res = parse(out)
    if rc == 255 and not res.get("number"):
        res["error"] = "couldn't log in to the offsite box over SSH"
    return res


# =============================================================
# 🧾 result
# =============================================================
def _num(v) -> str:
    return "?" if v is None else (f"{v:,.0f}" if v >= 10 else f"{v:.1f}")


def render(r: dict) -> str:
    lines = ["☁️ <b>Offsite box speed test</b> (speedtest.net)"]
    if r.get("down") is not None or r.get("up") is not None:
        lines.append(f"  ↓ {_num(r.get('down'))} Mbit/s · ↑ {_num(r.get('up'))} Mbit/s · ping "
                     f"{'?' if r.get('ping_ms') is None else r['ping_ms']} ms")
    if r.get("server"):
        lines.append(f"  <i>{html.escape(r['server'])}</i>")
    if r.get("number"):
        page, png = links(r["number"])
        lines += ["", "🔢 <b>Result link</b> (ends in a number):", f"<code>{page}</code>",
                  "🖼 Picture of it:", f"<code>{png}</code>", "",
                  "Tap a link to copy it. The speeds come from a Python test, so on a very fast "
                  "offsite box they're lower than Ookla's own app shows."]
    if r.get("error"):
        lines.append(f"  ⚠️ {html.escape(r['error'])}")
    return "\n".join(lines)


def _kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("🔄 Test the offsite box again", callback_data="sbs:run")]])


def button() -> InlineKeyboardButton:
    """For /speedtest's own keyboard."""
    return InlineKeyboardButton("☁️ Offsite box link", callback_data="sbs:ask")


# =============================================================
# 🤖 Telegram
# =============================================================
_lock = asyncio.Lock()


def _is_owner(update: Update) -> bool:
    u = update.effective_user
    return not OWNER_ID or (u is not None and u.id == OWNER_ID)


async def _edit(msg, text: str, kb=None) -> None:
    try:
        await msg.edit_text(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            raise


async def ask(target_msg) -> None:
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("☁️ Run it", callback_data="sbs:run"),
                                InlineKeyboardButton("✖️ Cancel", callback_data="sbs:no")]])
    await target_msg.reply_text(
        "☁️ <b>Offsite box speed test</b>\nRuns one speedtest.net test on the offsite box and gives a result "
        "link that ends in a number, for forms that refuse the /result/c/ kind. It takes about a "
        "minute and fills the offsite box's line meanwhile, so downloads there slow down for that minute.",
        parse_mode="HTML", reply_markup=kb)


async def run(msg) -> None:
    if _lock.locked():
        await _edit(msg, "☁️ An offsite box speed test is already running.")
        return
    async with _lock:
        await _edit(msg, "☁️ Testing the offsite box with speedtest.net (about a minute)…")
        res = await asyncio.to_thread(run_test)
        await _edit(msg, render(res), _kb())


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not _is_owner(update):
        await query.answer("Owner only", show_alert=True)
        return
    action = query.data.split(":", 1)[1]
    await query.answer()
    if action == "ask":
        await ask(query.message)
    elif action == "run":
        await run(query.message)
    elif action == "no":
        await _edit(query.message, "☁️ Offsite box speed test cancelled.")


def register(app) -> None:
    app.add_handler(CallbackQueryHandler(on_callback, pattern=r"^sbs:"))
    print("✅ Offsite box speed test registered  (/speedtest offsite · on demand only)")
