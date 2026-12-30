"""
🎛 features.py — switch whole parts of the bot, and the repo's CI, on and off  (/features)
=================================================================
🧰 More tools → 🎛 Features. One screen, three parts:

  🤖 Bot   parts of the bot you may not use (the offsite box, PrivIndex, Hermes, Claude, Codex…).
           Off = its buttons leave the menu and Telegram's "/" list, and its background work stops
           (each one sets the .env switches listed in FEATURES, over what .env says).
           Saved in features.json next to the bot (git-ignored); the bot reads it when it starts, so
           a change needs a restart: the screen offers ♻️ Restart once something changed.
  🧪 CI    the repo variables the pull-request workflows read (Codex review, the backup reviewers on
           the Pi, docs auto-merge…). Read and set with `gh` and the Pi owner's sign-in, like
           scripts/ci_switch.py. On = the variable is removed (each workflow's default is on), off =
           "off". HOSTED_CI and CODEX_GITHUB are switched by ci_switch.py on its own, so they are
           shown, not switched; "Auto-switching" (CI_SWITCH) turns that off.
  🛠 Away  the repo variable MAINTENANCE: which machines CI leaves alone for now (the PC, NpuLaptop,
           Hermes on the PC), e.g. NpuLaptop on a phone hotspot. Tap one to pause it, tap again when
           it is back. Words in the variable that this screen doesn't know are kept.

Settings (.env, optional)
  FEATURES_FILE    where the bot's switches are kept (default: features.json next to this file)
  CI_SWITCH_REPO   owner/name of the repo (default: the git remote "origin" of this checkout)

Callback prefix "ft:"  ·  ft:h (home) · ft:b:<id> (bot feature) · ft:c:<var> (CI switch) · ft:m:<word> (away) · ft:rs (restart)
"""
from __future__ import annotations

import asyncio
import html
import json
import os
import re
import subprocess

# telegram is imported where the screen needs it: torrent2, availability and cleanup import this
# module only for on(), and availability also runs outside the bot.

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


OWNER_ID = int(_env("TELEGRAM_ALLOWED_USER_ID", "0") or "0")

# =============================================================
# 🤖 the bot's features
# =============================================================
# (id, label, what it is, .env switches set while it is off, menu button ids hidden while it is off)
FEATURES = [
    ("offsite", "☁️ Offsite box",
     "downloads to the offsite box, its copies, its checks",
     {"QBIT_OFFSITE": "off", "DOWNLOADS_OFFSITE": "off"}, ["upl", "hnt", "spds"]),
    ("trackers", "🔐 PrivIndex",
     "private indexers in searches, freeleech",
     {"DL_PRIVATE_INDEXERS": "off"}, ["trk", "fl", "hnt", "rto"]),
    ("hermes", "🛠 Hermes",
     "the IT agent on your PC and its background watcher",
     {"HERMES_WATCH": "off"}, ["hm", "hmc", "hmj", "hms", "hmi"]),
    ("local_ai", "🧠 Local AI",
     "/ai on your PC (Ollama)",
     {}, ["ai", "aic", "ais", "aiw"]),
    ("claude", "🟠 Claude",
     "Claude Code on the Pi from the bot",
     {}, ["cl", "clt", "cls", "btw"]),
    ("codex", "🟢 Codex",
     "Codex on the Pi from the bot",
     {}, ["co", "cot", "cos"]),
    ("pc", "💻 PC power",
     "PC status, switch OS, restart, shut down",
     {}, ["pc"]),
    ("discover", "🧭 Discover",
     "trending picks and something to watch",
     {}, ["disc", "ton"]),
    ("av", "🎛 AV setup",
     "your TV and sound system profile",
     {}, ["avp", "avs"]),
    ("ready", "🍿 Ready-to-watch messages",
     "a message when a download can be watched",
     {"READY_WATCH": "off"}, []),
    ("stream", "🎬 Stream priority",
     "slows downloads while someone streams",
     {"STREAM_PRIORITY": "off"}, []),
    ("whatsapp", "💬 WhatsApp bot watch",
     "restarts the WhatsApp bot when it freezes or stops, and tells you",
     {"WA_WATCH": "off"}, []),
    ("deploy_news", "📰 Update news",
     "what changed after each update",
     {"DEPLOY_NEWS": "off"}, []),
    ("clean_import", "🏷 Clean names on import",
     "drops site tags like www.UIndex.org from new Sonarr/Radarr imports",
     {"CLEAN_ON_IMPORT": "off"}, []),
    ("keys_alert", "🔑 Key expiry alerts",
     "a message before a key or token expires, or when one stops working",
     {"KEYS_ALERT": "off"}, []),
    ("checkup", "🩺 Daily check-up",
     "one message a day with new errors from the logs and services",
     {"CHECKUP": "off"}, []),
]
FEATURE_IDS = [f[0] for f in FEATURES]
_BY_ID = {f[0]: f for f in FEATURES}


def features_file() -> str:
    return _env("FEATURES_FILE") or os.path.join(HERE, "features.json")


def _read_file() -> dict:
    try:
        with open(features_file(), encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_file(data: dict) -> None:
    path = features_file()
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1)
    os.replace(tmp, path)


def load_off() -> set[str]:
    """The features switched off in features.json (an unknown or missing file = all on)."""
    off = _read_file().get("off")
    return {f for f in off or [] if isinstance(f, str) and f in _BY_ID}


def save_off(off: set[str]) -> None:
    data = _read_file()
    data["off"] = sorted(off)
    _write_file(data)


def _ci_prev() -> dict[str, str]:
    """CI values that were set before a switch turned them off, e.g. CODEX_REVIEW=required."""
    prev = _read_file().get("ci_prev")
    if not isinstance(prev, dict):
        return {}
    return {k: v for k, v in prev.items() if k in CI_VARS and isinstance(v, str) and v and v != "off"}


def _save_ci_prev(var: str, value: str | None) -> None:
    data = _read_file()
    prev = data.get("ci_prev") if isinstance(data.get("ci_prev"), dict) else {}
    if value:
        prev[var] = value
    else:
        prev.pop(var, None)
    data["ci_prev"] = prev
    _write_file(data)


# What the running bot started with. Everything that hides or stops reads this, so the menu and
# the background work always agree until the next restart.
RUNNING_OFF: set[str] = load_off()


def apply_env() -> None:
    """Set the .env switches of every feature that is off. gsbot2 calls this right after it reads
    .env, before the other modules read their settings."""
    global RUNNING_OFF
    RUNNING_OFF = load_off()
    for fid in RUNNING_OFF:
        for k, v in _BY_ID[fid][3].items():
            os.environ[k] = v


def on(fid: str) -> bool:
    return fid not in RUNNING_OFF


def hidden_items() -> set[str]:
    return {item for fid in RUNNING_OFF for item in _BY_ID[fid][4]}


def is_hidden(item_id: str) -> bool:
    return item_id in hidden_items()


# =============================================================
# 🧪 CI switches (repo variables)
# =============================================================
# (variable, label, what "on" means)
CI_SWITCHES = [
    ("CODEX_REVIEW", "🤖 Codex review", "the merge gate asks Codex to review risky PRs"),
    ("CODEX_REASK", "🔁 Ask Codex again", "after new pushes to a risky PR"),
    ("CODEX_BACKUP", "🍓 Codex on the Pi", "reviews when Codex on GitHub can't"),
    ("CLAUDE_BACKUP", "🟠 Claude on the Pi", "reviews when Codex can't, anywhere"),
    ("CODEX_TRIAGE", "💬 Answer Codex comments", "replies to Codex findings, resolves false ones"),
    ("DOCS_SYNC", "📄 Docs PRs", "docs-sync opens a docs PR when a merge leaves the docs out of date"),
    ("DOCS_SYNC_AUTOMERGE", "📝 Docs auto-merge", "docs-sync merges its own docs PRs"),
    ("DOCS_FAST_MERGE", "📚 Docs-only merge", "the merge gate approves and merges your docs-only PRs once the secret scan passed"),
    ("GATE_NEEDS_YOU", "🔎 \"PR needs you\" messages", "Telegram when the merge gate leaves a PR for you (the PR comment stays)"),
    ("PUBLIC_DOCS_SYNC", "🌐 Public docs PRs", "docs changes go to the public copy as a PR (cleaned first)"),
    ("PUBLIC_LIVE_DATA", "📊 Public live figures", "counts-only live figures go to the public demo site every 30 minutes"),
    ("CI_SWITCH", "🔀 Auto-switching", "ci_switch.py moves CI off GitHub's runners and Codex at their limits"),
]
CI_VARS = [c[0] for c in CI_SWITCHES]
# switched by scripts/ci_switch.py on its own: shown only
CI_AUTO = [("HOSTED_CI", "GitHub's runners"), ("CODEX_GITHUB", "Codex on GitHub")]


def ci_is_on(var: str, value: str | None) -> bool:
    """Every switch here is on unless its variable is "off" (missing = the workflow's default, on).
    CODEX_REVIEW also takes "required" (every PR), which is on too."""
    return (value or "").strip().lower() != "off"


class GhError(RuntimeError):
    pass


def _gh(args: list[str], timeout: int = 30) -> str:
    try:
        p = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        raise GhError("gh (GitHub CLI) isn't installed on the Pi") from None
    except subprocess.TimeoutExpired:
        raise GhError("GitHub didn't answer in time") from None
    if p.returncode != 0:
        err = (p.stderr or p.stdout or "").strip()
        if "auth login" in err or "not logged" in err.lower():
            raise GhError("gh isn't signed in: run <code>gh auth login</code> on the Pi, as the bot's user")
        raise GhError(html.escape(err.splitlines()[-1][:200] if err else "gh failed"))
    return p.stdout


def repo_slug() -> str:
    if _env("CI_SWITCH_REPO"):
        return _env("CI_SWITCH_REPO")
    try:
        url = subprocess.run(["git", "-C", REPO_ROOT, "remote", "get-url", "origin"],
                             capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        url = ""
    m = re.search(r"github\.com[:/]([^/]+/[^/]+?)(?:\.git)?/?$", url)
    if not m:
        raise GhError("this checkout's origin isn't a GitHub repo (set CI_SWITCH_REPO in .env)")
    return m.group(1)


def ci_read() -> dict[str, str]:
    """Blocking. Repo variable → value, for every variable the repo has."""
    slug = repo_slug()
    # every page: a switch missing from the read would be POSTed (409) or never removed
    out = _gh(["api", "--paginate", f"repos/{slug}/actions/variables?per_page=100",
               "--jq", ".variables[] | {name, value}"])
    found = {}
    for line in out.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            raise GhError("GitHub's answer couldn't be read") from None
        if isinstance(row, dict) and row.get("name"):
            found[row["name"]] = row.get("value") or ""
    return found


def ci_set(var: str, turn_on: bool, current: str | None) -> None:
    """Blocking. Off = set the variable to "off". On = put back the value it had before it was
    switched off here (e.g. CODEX_REVIEW=required), or remove it (the workflows' default).
    current is the variable's value now, None when it isn't set."""
    if var not in CI_VARS:
        raise GhError("unknown switch")
    slug = repo_slug()
    if turn_on:
        before = _ci_prev().get(var)
        if before and current is not None:
            _gh(["api", "-X", "PATCH", f"repos/{slug}/actions/variables/{var}",
                 "-f", f"name={var}", "-f", f"value={before}"])
        elif current is not None:
            _gh(["api", "-X", "DELETE", f"repos/{slug}/actions/variables/{var}"])
        _save_ci_prev(var, None)
        return
    if current is not None:
        _gh(["api", "-X", "PATCH", f"repos/{slug}/actions/variables/{var}", "-f", f"name={var}", "-f", "value=off"])
    else:
        _gh(["api", "-X", "POST", f"repos/{slug}/actions/variables", "-f", f"name={var}", "-f", "value=off"])
    if current and current != "off":
        _save_ci_prev(var, current)


# =============================================================
# 🛠 away (repo variable MAINTENANCE)
# =============================================================
MAINT_VAR = "MAINTENANCE"
# (word the workflows look for, label, what is paused while it is there)
MAINT_WORDS = [
    ("pad", "💻 NpuLaptop", "the scripts check runs on the PC or the Pi instead"),
    ("pc", "🖥 PC", "jobs for the PC's runners are skipped (Dependabot's PRs wait for it)"),
    ("hermes", "🧠 Hermes", "the Hermes health check is skipped"),
]
MAINT_IDS = [m[0] for m in MAINT_WORDS]


def maint_words(value: str | None) -> list[str]:
    """MAINTENANCE="pc, hermes" → ["pc", "hermes"] (same reading as scripts/ci_switch.py)."""
    return [w for w in (x.strip().lower() for x in re.split(r"[,\s]+", value or "")) if w]


def maint_toggle(value: str | None, word: str) -> str:
    """The variable's new value with word added or taken out. Other words stay, in their order."""
    words = maint_words(value)
    if word in words:
        words = [w for w in words if w != word]
    else:
        words.append(word)
    return ",".join(dict.fromkeys(words))


def maint_set(word: str, current: str | None) -> bool:
    """Blocking. Flip one word of MAINTENANCE; the variable is removed when no word is left.
    current is the variable's value now, None when it isn't set. True = the word is in it now."""
    if word not in MAINT_IDS:
        raise GhError("unknown machine")
    slug = repo_slug()
    new = maint_toggle(current, word)
    if not new:
        if current is not None:
            _gh(["api", "-X", "DELETE", f"repos/{slug}/actions/variables/{MAINT_VAR}"])
    elif current is not None:
        _gh(["api", "-X", "PATCH", f"repos/{slug}/actions/variables/{MAINT_VAR}",
             "-f", f"name={MAINT_VAR}", "-f", f"value={new}"])
    else:
        _gh(["api", "-X", "POST", f"repos/{slug}/actions/variables", "-f", f"name={MAINT_VAR}", "-f", f"value={new}"])
    return word in maint_words(new)


# =============================================================
# ⌨️ the screen
# =============================================================
def _mark(on_: bool) -> str:
    return "✅" if on_ else "⛔"


def screen(saved_off: set[str], ci: dict[str, str] | None, ci_error: str = "") -> tuple[str, "InlineKeyboardMarkup"]:
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    lines = ["🎛 <b>Features</b>",
             "<i>Tap to switch. Off hides the buttons and stops the background work.</i>", "",
             "🤖 <b>Bot</b>"]
    for fid, label, desc, _, _ in FEATURES:
        on_now, on_saved = fid not in RUNNING_OFF, fid not in saved_off
        note = "" if on_now == on_saved else f"  <i>({'on' if on_saved else 'off'} after restart)</i>"
        lines.append(f"{_mark(on_now)} {label}: {html.escape(desc)}{note}")
    lines += ["", "🧪 <b>CI</b> <i>(repo settings for pull requests)</i>"]
    if ci is None:
        lines.append(f"⚠️ Can't read them: {ci_error or 'unknown error'}")
    else:
        for var, label, desc in CI_SWITCHES:
            val = ci.get(var, "")
            extra = " (every PR)" if var == "CODEX_REVIEW" and val.lower() == "required" else ""
            lines.append(f"{_mark(ci_is_on(var, val))} {label}{extra}: {html.escape(desc)}")
        auto = " · ".join(f"{label} {'off' if (ci.get(v) or '').lower() == 'off' else 'on'}" for v, label in CI_AUTO)
        lines.append(f"<i>Switched on their own: {auto}</i>")
        away = maint_words(ci.get(MAINT_VAR))
        lines += ["", "🛠 <b>Away</b> <i>(machines CI leaves alone for now)</i>"]
        for word, label, desc in MAINT_WORDS:
            lines.append(f"{'⏸' if word in away else '▶️'} {label}: "
                         + (f"paused, {html.escape(desc)}" if word in away else "in use"))
        other = [w for w in away if w not in MAINT_IDS]
        if other:
            lines.append(f"<i>Also in MAINTENANCE: {html.escape(', '.join(other))}</i>")

    rows, bot_btns = [], []
    for fid, label, _, _, _ in FEATURES:
        bot_btns.append(InlineKeyboardButton(f"{_mark(fid not in saved_off)} {label}", callback_data=f"ft:b:{fid}"))
    rows += [bot_btns[i:i + 2] for i in range(0, len(bot_btns), 2)]
    if saved_off != RUNNING_OFF:
        rows.append([InlineKeyboardButton("♻️ Restart the bot to apply", callback_data="ft:rs")])
    if ci is not None:
        ci_btns = [InlineKeyboardButton(f"{_mark(ci_is_on(v, ci.get(v, '')))} {label}", callback_data=f"ft:c:{v}")
                   for v, label, _ in CI_SWITCHES]
        rows += [ci_btns[i:i + 2] for i in range(0, len(ci_btns), 2)]
        away = maint_words(ci.get(MAINT_VAR))
        rows.append([InlineKeyboardButton(f"{'▶️ Use' if w in away else '⏸ Pause'} {label.split(' ', 1)[1]}",
                                          callback_data=f"ft:m:{w}") for w, label, _ in MAINT_WORDS])
    rows.append([InlineKeyboardButton("🔄 Refresh", callback_data="ft:h"),
                 InlineKeyboardButton("🏠 Menu", callback_data="mn:h")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def _ci_state() -> tuple[dict[str, str] | None, str]:
    try:
        return await asyncio.to_thread(ci_read), ""
    except GhError as e:
        return None, str(e)


def _is_owner(update) -> bool:
    u = update.effective_user
    return not OWNER_ID or (u is not None and u.id == OWNER_ID)


async def features_cmd(update, context) -> None:
    if not _is_owner(update):
        return
    ci, err = await _ci_state()
    text, kb = screen(load_off(), ci, err)
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)


async def _show(q, ci, err) -> None:
    from telegram.error import TelegramError
    text, kb = screen(load_off(), ci, err)
    try:
        await q.edit_message_text(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
    except TelegramError as e:
        if "not modified" not in str(e).lower():
            raise


async def on_callback(update, context) -> None:
    from telegram.error import TelegramError
    q = update.callback_query
    if not _is_owner(update):
        await q.answer("Owner only", show_alert=True)
        return
    parts = q.data.split(":", 2)
    kind = parts[1] if len(parts) > 1 else "h"
    arg = parts[2] if len(parts) > 2 else ""

    if kind == "b" and arg in _BY_ID:
        off = load_off()
        off ^= {arg}
        save_off(off)
        await q.answer(f"{_BY_ID[arg][1]}: {'off' if arg in off else 'on'} after a restart")
        ci, err = await _ci_state()
        await _show(q, ci, err)
    elif kind == "c" and arg in CI_VARS:
        ci, err = await _ci_state()
        if ci is None:
            await q.answer("Can't read the CI settings", show_alert=True)
            await _show(q, ci, err)
            return
        turn_on = not ci_is_on(arg, ci.get(arg))
        try:
            await asyncio.to_thread(ci_set, arg, turn_on, ci.get(arg))
        except GhError as e:
            await q.answer(re.sub(r"<[^>]+>", "", str(e))[:190], show_alert=True)
            return
        label = next(c[1] for c in CI_SWITCHES if c[0] == arg)
        await q.answer(f"{label}: {'on' if turn_on else 'off'}")
        ci, err = await _ci_state()
        await _show(q, ci, err)
    elif kind == "m" and arg in MAINT_IDS:
        ci, err = await _ci_state()
        if ci is None:
            await q.answer("Can't read the CI settings", show_alert=True)
            await _show(q, ci, err)
            return
        try:
            paused = await asyncio.to_thread(maint_set, arg, ci.get(MAINT_VAR))
        except GhError as e:
            await q.answer(re.sub(r"<[^>]+>", "", str(e))[:190], show_alert=True)
            return
        label = next(m[1] for m in MAINT_WORDS if m[0] == arg)
        await q.answer(f"{label}: {'paused, CI leaves it alone' if paused else 'in use again'}")
        ci, err = await _ci_state()
        await _show(q, ci, err)
    elif kind == "rs":
        await q.answer("Restarting…")
        try:
            await q.edit_message_text("♻️ <b>Restarting the bot</b> to apply the feature switches…", parse_mode="HTML")
        except TelegramError:
            pass
        import fixer
        fixer.request_restart(context)
    else:
        await q.answer()
        ci, err = await _ci_state()
        await _show(q, ci, err)


def register(app) -> None:
    from telegram.ext import CallbackQueryHandler, CommandHandler
    app.add_handler(CommandHandler("features", features_cmd))
    app.add_handler(CallbackQueryHandler(on_callback, pattern=r"^ft:"))
    off = ", ".join(sorted(RUNNING_OFF)) or "none"
    print(f"✅ /features registered  (switched off: {off})")
