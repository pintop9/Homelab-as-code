"""
📰 deploynews.py — "what's new" after every auto-update  (/whatsnew)
=================================================================
scripts/pi-deploy.sh writes deploy_state.json ({"old", "new", "done", "ts"}) after it
updates the Pi. The bot (restarted with the new code when the bot changed) picks it up
within a minute and posts one summary:

  🚀 Deployed abc1234 → def5678
  What's new
   • #66 /tonight: 10 picks with trailer links
   • #64 Hermes: delete now for removed media
  In plain words   (the local AI, 2-4 lines; skipped when the PC is off: never Claude)
  Applied          (bot restarted, containers updated, …)
  [📄 All changes on GitHub]

/whatsnew shows the last summary again. Switch it off in /alerts (🚀 Deploy summary).

Env
  DEPLOY_NEWS        on/off (default on)
  GSBOT_GITHUB_REPO  owner/repo for the links (default your-github-user/homelab-as-code)
"""
from __future__ import annotations

import asyncio
import html
import json
import os
import re
import subprocess
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import CommandHandler, ContextTypes

try:
    import alert_log as _alert_log
except Exception:  # noqa: BLE001 — the history is optional, alerts are not
    _alert_log = None


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name, default) or "").strip()


BOT_DIR = os.path.dirname(os.path.abspath(__file__))
OWNER_ID = int(_env("TELEGRAM_ALLOWED_USER_ID", "0") or "0")
ENABLED = _env("DEPLOY_NEWS", "on").lower() != "off"
REPO = _env("GSBOT_GITHUB_REPO", "your-github-user/homelab-as-code")
STATE_FILE = os.path.join(BOT_DIR, "deploy_state.json")         # written by pi-deploy.sh
SENT_FILE = os.path.join(BOT_DIR, "deploynews_state.json")      # what the bot already posted
SUBS_FILE = _env("SUBSCRIBERS_FILE", "subscribers.json")
_SHA = re.compile(r"^[0-9a-f]{7,40}$")


def _load(path: str, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _git(*args: str) -> str:
    try:
        root = subprocess.run(["git", "-C", BOT_DIR, "rev-parse", "--show-toplevel"],
                              capture_output=True, text=True, timeout=10).stdout.strip()
        r = subprocess.run(["git", "-C", root or BOT_DIR, *args], capture_output=True, text=True, timeout=20)
        return r.stdout
    except Exception:  # noqa: BLE001
        return ""


def changes(old: str, new: str) -> tuple[list[dict], list[str]]:
    """Merged PRs ({num, title, body}) and other commit subjects between two commits."""
    prs, others, in_pr = [], [], set()
    raw = _git("log", "--first-parent", "--format=%H%x1f%s%x1f%b%x1e", f"{old}..{new}")
    for rec in raw.split("\x1e"):
        if "\x1f" not in rec:
            continue
        sha, subject, body = (rec.strip("\n").split("\x1f") + ["", ""])[:3]
        m = re.match(r"Merge pull request #(\d+) from \S+", subject)
        if m:
            lines = [ln.strip() for ln in body.strip().splitlines() if ln.strip()]
            title = lines[0] if lines else f"PR #{m.group(1)}"
            prs.append({"num": int(m.group(1)), "title": title, "body": " ".join(lines[1:])[:300]})
            in_pr.add(sha)
            continue
        m = re.search(r"\(#(\d+)\)$", subject)              # squash merge: "Title (#66)"
        if m:
            prs.append({"num": int(m.group(1)), "title": subject[:m.start()].strip(),
                        "body": " ".join(body.split())[:300]})
            continue
        if subject.startswith("hermes: deploy hermes-ssh-mcp"):   # the image-pin bot commit
            others.append("Hermes tool server image updated")
            continue
        others.append(subject)
    return prs[::-1], others[::-1]


def areas(old: str, new: str) -> list[str]:
    files = _git("diff", "--name-only", old, new).split()
    found = []
    rules = [("scripts/gsbot/", "🤖 bot"), ("docker-compose", "🐳 containers"), ("hermes/", "🛠 Hermes setup"),
             ("config/kometa/", "🎞 Kometa"), ("scripts/", "📜 scripts"), (".github/", "⚙️ GitHub Actions")]
    for prefix, label in rules:
        hit = [f for f in files if f.startswith(prefix)]
        if prefix == "scripts/":
            hit = [f for f in hit if not f.startswith("scripts/gsbot/")]
        if hit and label not in found:
            found.append(label)
    return found


async def _plain_words(prs: list[dict], others: list[str]) -> str:
    """2-4 plain lines from the local AI; '' when the PC is off (never a paid call)."""
    if not prs and not others:
        return ""
    try:
        import local_ai
    except Exception:  # noqa: BLE001
        return ""
    items = [f"- PR #{p['num']}: {p['title']}. {p['body']}" for p in prs] + [f"- {o}" for o in others[:10]]
    prompt = ("These changes were just deployed to the owner's Raspberry Pi media server and its Telegram bot. "
              "In 2-4 short bullet lines, tell him what he can now do or what works differently, in plain "
              "words, no code names or file names. Only use what is listed, invent nothing.\n\n"
              + "\n".join(items))
    try:
        text, _ = await asyncio.wait_for(local_ai.ask(prompt, allow_fallback=False), timeout=90)
    except Exception:  # noqa: BLE001
        return ""
    return (text or "").strip()[:900]


def _render(st: dict, prs: list[dict], others: list[str], ai: str) -> tuple[str, InlineKeyboardMarkup | None]:
    old, new = st["old"][:7], st["new"][:7]
    when = time.strftime("%H:%M", time.localtime(st.get("ts") or time.time()))
    lines = [f"🚀 <b>Deployed</b> <code>{old}</code> → <code>{new}</code> · {when}"]
    ar = areas(st["old"], st["new"])
    if ar:
        lines.append("<i>" + " · ".join(ar) + "</i>")
    if prs or others:
        lines += ["", "<b>What's new</b>"]
        for p in prs[:10]:
            url = f"https://github.com/{REPO}/pull/{p['num']}"
            lines.append(f"• <a href=\"{url}\">#{p['num']}</a> {html.escape(p['title'][:120])}")
        for o in others[:6]:
            lines.append(f"• {html.escape(o[:120])}")
        if len(others) > 6:
            lines.append(f"• … and {len(others) - 6} more commits")
    if ai:
        lines += ["", "<b>In plain words</b>", html.escape(ai)]
    done = [d for d in st.get("done") or [] if d]
    lines += ["", "<b>Applied</b>"] + [f"✔ {html.escape(d)}" for d in done] if done else []
    kb = InlineKeyboardMarkup([[InlineKeyboardButton(
        "📄 All changes on GitHub", url=f"https://github.com/{REPO}/compare/{st['old']}...{st['new']}")]])
    return "\n".join(lines)[:4000], kb


def _enabled_for_owner() -> bool:
    prefs = _load(SUBS_FILE, {}).get(str(OWNER_ID), {})
    return bool(prefs.get("deploy_news", True))


async def build(st: dict) -> tuple[str, InlineKeyboardMarkup | None]:
    prs, others = await asyncio.to_thread(changes, st["old"], st["new"])
    ai = await _plain_words(prs, others)
    return await asyncio.to_thread(_render, st, prs, others, ai)


async def news_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    st = _load(STATE_FILE, {})
    if not (isinstance(st, dict) and _SHA.match(str(st.get("old", ""))) and _SHA.match(str(st.get("new", "")))):
        return
    sent = _load(SENT_FILE, {})
    if sent.get("new") == st["new"]:
        return
    # remember first, so a crash while building can't make it post every minute
    try:
        with open(f"{SENT_FILE}.tmp", "w") as f:
            json.dump({"new": st["new"], "ts": time.time()}, f)
        os.replace(f"{SENT_FILE}.tmp", SENT_FILE)   # whole file or the old one, never half
    except OSError:
        return
    if not (OWNER_ID and _enabled_for_owner()):
        return
    text, kb = await build(st)
    if _alert_log:
        _alert_log.note('deploy', text)
    try:
        await context.bot.send_message(OWNER_ID, text, parse_mode="HTML", reply_markup=kb,
                                       disable_web_page_preview=True)
    except TelegramError as e:
        print(f"[deploynews] send failed: {e}")


async def whatsnew_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    u = update.effective_user
    if not (OWNER_ID and u and u.id == OWNER_ID):
        return
    st = _load(STATE_FILE, {})
    if not (_SHA.match(str(st.get("old", ""))) and _SHA.match(str(st.get("new", "")))):
        # no deploy recorded yet: show the last 10 commits instead
        head = _git("rev-parse", "HEAD").strip()
        base = _git("rev-parse", "HEAD~10").strip() or head
        st = {"old": base, "new": head, "done": [], "ts": time.time()}
    msg = await update.message.reply_text("📰 Putting it together…")
    text, kb = await build(st)
    try:
        await msg.edit_text(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
    except TelegramError:
        await update.message.reply_text(text, parse_mode="HTML", reply_markup=kb,
                                        disable_web_page_preview=True)


def register(app) -> None:
    app.add_handler(CommandHandler("whatsnew", whatsnew_cmd))
    if ENABLED and app.job_queue:
        app.job_queue.run_repeating(news_job, interval=60, first=30, name="deploy_news")
    print(f"✅ /whatsnew registered  (deploy summary {'on' if ENABLED else 'off'})")
