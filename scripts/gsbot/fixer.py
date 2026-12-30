"""
🛠 /fix — catch and fix bot bugs from Telegram (no computer needed)
=================================================================
  /fix                 menu: Hermes health check / explain an error, recent errors, live log,
                       self-test, what's new, update, restart, rollback
  /fix <what broke>    file a bug report (recent errors + log attached)

• Every unhandled exception is recorded with its traceback and the owner
  gets ONE short alert per distinct error (rate-limited) with a button to
  see it / report it.
• Everything the bot prints is kept in a ring buffer (secrets redacted), so
  "📜 Live log" shows what happened right before a bug.
• ⬆️ Update pulls the latest code from GitHub (main, or the test branch where
  fixes land before merge), compiles every .py first, backs up the running
  files, then restarts. If the new code doesn't compile, nothing changes.
  ⏪ Rollback goes back one update: to the commit the checkout was on before its
  latest update, whether a merge's deploy or ⬆️ Update made it (the confirm
  screen shows both commits). Outside a git checkout it restores the backup.
• 🔁 Retry the deploy (only there when main's newest commit isn't fully applied: rolled back, or cut
  off halfway) runs scripts/pi-deploy.sh again, health check included.
• Bug reports go to bug_reports/*.md, and to a GitHub issue when
  GITHUB_TOKEN + GSBOT_GITHUB_REPO are set.

Owner only: needs TELEGRAM_ALLOWED_USER_ID (update/restart/rollback are refused otherwise).
Callback prefix: "fx:".
"""

from __future__ import annotations

import asyncio
import collections
import fcntl
import glob
import html
import json
import os
import py_compile
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
from datetime import datetime

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes

import freezeguard

try:
    import alert_log as _alert_log
except Exception:  # noqa: BLE001 — the history is optional, alerts are not
    _alert_log = None


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name, default) or "").strip()


BOT_DIR = os.path.dirname(os.path.abspath(__file__))
OWNER_ID = int(_env("TELEGRAM_ALLOWED_USER_ID", "0") or "0")
REPO_DIR = _env("GSBOT_REPO_DIR", "")              # git checkout, if the bot dir isn't one
REPO_SUBDIR = _env("GSBOT_REPO_SUBDIR", "scripts/gsbot")
MAIN_BRANCH = _env("GSBOT_UPDATE_BRANCH", "main")
TEST_BRANCH = _env("GSBOT_TEST_BRANCH", "")        # optional: a branch to try before merging
GITHUB_REPO = _env("GSBOT_GITHUB_REPO", "your-github-user/homelab-as-code")
GITHUB_TOKEN = _env("GITHUB_TOKEN", "")
BACKUP_DIR = os.path.join(BOT_DIR, ".fix_backup")
REPORT_DIR = os.path.join(BOT_DIR, "bug_reports")
ALERT_COOLDOWN = int(_env("FIX_ALERT_COOLDOWN", "600"))
LOG_LINES = 400

# =============================================================
# 📜 log capture (+ redaction)
# =============================================================
_LOG: collections.deque[str] = collections.deque(maxlen=LOG_LINES)
_ERRORS: collections.deque[dict] = collections.deque(maxlen=30)
_ALERTED: dict[str, float] = {}
_LOCK = threading.Lock()
RESTART_REQUESTED = False
STARTED_AT = time.time()


_EXTRA_SECRETS: set[str] = set()


def add_secret(value: str) -> None:
    """Redact a value typed at runtime (e.g. a tracker password) from logs."""
    if value and len(value) >= 4:
        _EXTRA_SECRETS.add(value)


def _secrets() -> list[str]:
    out = list(_EXTRA_SECRETS)
    for k, v in os.environ.items():
        if v and len(v) >= 6 and re.search(r"TOKEN|PASS|KEY|SECRET", k, re.IGNORECASE):
            out.append(v)
    return sorted(set(out), key=len, reverse=True)


def redact(text: str) -> str:
    for sec in _secrets():
        text = text.replace(sec, "«redacted»")
    text = re.sub(r"(apikey=)[^&\s]+", r"\1«redacted»", text, flags=re.IGNORECASE)
    text = re.sub(r"\b\d{8,10}:[A-Za-z0-9_-]{30,}\b", "«bot-token»", text)
    return text


class _Tee:
    def __init__(self, stream):
        self._s = stream
        self._buf = ""

    def write(self, data):
        try:
            self._s.write(data)
        except Exception:
            pass
        with _LOCK:
            self._buf += data
            while "\n" in self._buf:
                line, self._buf = self._buf.split("\n", 1)
                if line.strip():
                    _LOG.append(f"{datetime.now().strftime('%H:%M:%S')} {line}")
        return len(data)

    def flush(self):
        try:
            self._s.flush()
        except Exception:
            pass

    def __getattr__(self, name):
        return getattr(self._s, name)


def install() -> None:
    """Call as early as possible (before other modules print)."""
    if not isinstance(sys.stdout, _Tee):
        sys.stdout = _Tee(sys.stdout)
    if not isinstance(sys.stderr, _Tee):
        sys.stderr = _Tee(sys.stderr)


def recent_log(n: int = 40) -> list[str]:
    with _LOCK:
        return [redact(x) for x in list(_LOG)[-n:]]


# =============================================================
# 🐞 error recording + owner alert
# =============================================================
def _where(tb: list[str]) -> str:
    frames = [m for line in tb for m in [re.search(r'File "([^"]+)", line (\d+), in (\S+)', line)] if m]
    ours = [m for m in frames if BOT_DIR in m.group(1)] or frames
    if not ours:
        return "?"
    m = ours[-1]
    return f"{os.path.basename(m.group(1))}:{m.group(2)} in {m.group(3)}"


def _describe_update(update) -> str:
    try:
        if isinstance(update, Update):
            if update.callback_query:
                return f"button {update.callback_query.data!r}"
            if update.message and update.message.text:
                return f"message {update.message.text[:60]!r}"
        return "background task" if update is None else type(update).__name__
    except Exception:
        return "?"


def record_error(update, err: BaseException) -> dict:
    tb = traceback.format_exception(type(err), err, err.__traceback__)
    entry = {
        "ts": time.time(),
        "type": type(err).__name__,
        "msg": redact(str(err))[:300],
        "where": _where(tb),
        "trigger": redact(_describe_update(update)),
        "tb": redact("".join(tb))[-3000:],
    }
    entry["sig"] = f"{entry['type']}@{entry['where']}"
    _ERRORS.append(entry)
    return entry


def capture_background(where: str, err: BaseException, bot=None) -> None:
    """For exceptions swallowed inside background tasks (no PTB error handler
    sees those): record + alert the owner. Safe to call from any coroutine."""
    entry = record_error(None, err)
    entry["trigger"] = where
    if bot is not None and OWNER_ID:
        import types
        try:
            asyncio.get_running_loop().create_task(alert_owner(types.SimpleNamespace(bot=bot), entry))
        except RuntimeError:
            pass


async def alert_owner(context, entry: dict) -> None:
    if not OWNER_ID:
        return
    last = _ALERTED.get(entry["sig"], 0)
    if time.time() - last < ALERT_COOLDOWN:
        return
    _ALERTED[entry["sig"]] = time.time()
    idx = len(_ERRORS) - 1
    text = (f"🐞 <b>Bug caught</b> · <code>{html.escape(entry['type'])}</code>\n"
            f"<i>{html.escape(entry['msg'][:200], quote=False)}</i>\n"
            f"📍 <code>{html.escape(entry['where'])}</code> · after {html.escape(entry['trigger'])}")
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔍 Details", callback_data=f"fx:e:{idx}"),
                                InlineKeyboardButton("🚑 Ask Hermes", callback_data=f"fx:X:{idx}"),
                                InlineKeyboardButton("📝 Report it", callback_data=f"fx:r:{idx}")]])
    if _alert_log:
        _alert_log.note('errors', text)
    try:
        await context.bot.send_message(OWNER_ID, text, parse_mode="HTML", reply_markup=kb)
    except TelegramError as e:
        print(f"[fix] could not alert owner: {e}")


# =============================================================
# 🔧 git / update / rollback
# =============================================================
def _run(cmd: list[str], cwd: str, timeout: int = 60) -> tuple[int, str]:
    try:
        p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout + p.stderr).strip()
    except Exception as e:
        return 1, f"{type(e).__name__}: {e}"


def _repo() -> tuple[str | None, str]:
    """(repo_root, path of the bot files inside it)."""
    rc, out = _run(["git", "rev-parse", "--show-toplevel"], BOT_DIR)
    if rc == 0:
        return out.splitlines()[-1], BOT_DIR
    if REPO_DIR and os.path.isdir(os.path.join(REPO_DIR, ".git")):
        return REPO_DIR, os.path.join(REPO_DIR, REPO_SUBDIR)
    return None, BOT_DIR


def _bot_files(d: str) -> list[str]:
    return sorted(glob.glob(os.path.join(d, "*.py")))


def build_info() -> str:
    root, _ = _repo()
    if not root:
        return "not a git checkout"
    _, head = _run(["git", "log", "-1", "--format=%h %s (%cr)"], root)
    _, br = _run(["git", "rev-parse", "--abbrev-ref", "HEAD"], root)
    return f"{br.strip()} @ {head.strip()[:90]}"


def check_updates(branch: str) -> tuple[bool, str]:
    root, _ = _repo()
    if not root:
        return False, ("This bot folder isn't a git checkout. Clone the repo on the Pi and run the bot "
                       "from <code>scripts/gsbot</code>, or set <code>GSBOT_REPO_DIR</code> to the clone.")
    rc, out = _run(["git", "fetch", "--quiet", "origin", branch], root, timeout=90)
    if rc != 0:
        return False, f"git fetch failed:\n<pre>{html.escape(redact(out)[-800:])}</pre>"
    _, log = _run(["git", "log", "--oneline", "--no-decorate", f"HEAD..origin/{branch}"], root)
    log = log.strip()
    if not log:
        return True, f"✅ Already up to date with <code>{html.escape(branch)}</code>."
    lines = log.splitlines()
    shown = "\n".join(lines[:12]) + (f"\n… +{len(lines) - 12} more" if len(lines) > 12 else "")
    return True, (f"⬆️ <b>{len(lines)} new commit(s)</b> on <code>{html.escape(branch)}</code>:\n"
                  f"<pre>{html.escape(shown)}</pre>")


def _backup() -> str:
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    dst = os.path.join(BACKUP_DIR, ts)
    os.makedirs(dst, exist_ok=True)
    for f in _bot_files(BOT_DIR):
        shutil.copy2(f, dst)
    root, _ = _repo()
    if root:
        _, head = _run(["git", "rev-parse", "HEAD"], root)
        with open(os.path.join(dst, "HEAD"), "w") as fh:
            fh.write(head.strip())
    # keep the last 5 backups
    for old in sorted(glob.glob(os.path.join(BACKUP_DIR, "*")))[:-5]:
        shutil.rmtree(old, ignore_errors=True)
    return dst


def _compile_all(d: str) -> str:
    errs = []
    for f in _bot_files(d):
        try:
            py_compile.compile(f, doraise=True)
        except py_compile.PyCompileError as e:
            errs.append(str(e))
    return "\n".join(errs)


def apply_update(branch: str) -> tuple[bool, str]:
    root, src_dir = _repo()
    if not root:
        return False, "not a git checkout"
    rc, out = _run(["git", "status", "--porcelain", "--untracked-files=no"], root)
    if out.strip():
        return False, ("Local code changes on the Pi block the update:\n"
                       f"<pre>{html.escape(out[:600])}</pre>Commit/stash them, or ⏪ rollback first.")
    backup = _backup()
    rc, out = _run(["git", "fetch", "--quiet", "origin", branch], root, timeout=90)
    if rc == 0:
        _, cur = _run(["git", "rev-parse", "--abbrev-ref", "HEAD"], root)
        if cur.strip() != branch:
            rc, out = _run(["git", "checkout", "-B", branch, f"origin/{branch}"], root)
        else:
            rc, out = _run(["git", "merge", "--ff-only", f"origin/{branch}"], root)
    if rc != 0:
        return False, f"git update failed (nothing changed):\n<pre>{html.escape(redact(out)[-800:])}</pre>"
    bad = _compile_all(src_dir)
    if bad:
        _run(["git", "reset", "--hard", open(os.path.join(backup, "HEAD")).read().strip()], root)
        return False, ("❌ New code doesn't compile — reverted, bot unchanged:\n"
                       f"<pre>{html.escape(bad[-1200:])}</pre>")
    if os.path.realpath(src_dir) != os.path.realpath(BOT_DIR):
        for f in _bot_files(src_dir):
            shutil.copy2(f, BOT_DIR)
    return True, f"✅ Updated to <code>{html.escape(build_info())}</code> (backup: {os.path.basename(backup)})"


def _state_dir() -> str:
    """Where scripts/pi-deploy.sh keeps its state (the same rule as its STATE_DIR)."""
    return os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")


def rollback_target(root: str) -> dict | None:
    """The commit the checkout was on before its latest update, however that update arrived
    (a merge deployed by scripts/pi-deploy.sh, or ⬆️ Update here): the newest earlier position of
    HEAD that is older than where it is now. None when there is none.
    Until 2026-12-24 ⏪ went to the backup of the last ⬆️ Update tap, which was 254 commits and
    36 hours back, because deploys after a merge never made a backup."""
    rc, head = _run(["git", "rev-parse", "HEAD"], root)
    if rc != 0:
        return None
    head = head.strip()
    rc, out = _run(["git", "reflog", "-200", "--format=%H"], root)
    if rc != 0:
        return None
    seen = set()
    for sha in out.split():
        if sha == head or sha in seen:
            continue
        seen.add(sha)
        if _run(["git", "merge-base", "--is-ancestor", sha, head], root)[0] != 0:
            continue                       # newer or on another branch: that would not be going back
        _, count = _run(["git", "rev-list", "--count", f"{sha}..{head}"], root)
        _, was = _run(["git", "log", "-1", "--format=%h %s", sha], root)
        _, now = _run(["git", "log", "-1", "--format=%h %s", head], root)
        return {"sha": sha, "head": head, "commits": int(count.strip() or 0) if count.strip().isdigit() else 0,
                "was": was.strip()[:80], "now": now.strip()[:80]}
    return None


def _hold_deploys(root: str, target: str) -> None:
    """Tell scripts/pi-deploy.sh the Pi runs target on purpose: main's newest commit is marked as
    rolled back, so the automatic deploy waits for a newer merge instead of pulling it again within
    minutes (the mark its own health check uses). Never fails the rollback."""
    try:
        rc, main = _run(["git", "rev-parse", f"origin/{MAIN_BRANCH}"], root)
        d = _state_dir()
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "pi-deploy-applied"), "w") as fh:
            fh.write(target + "\n")
        if rc == 0 and main.strip() and main.strip() != target:
            with open(os.path.join(d, "pi-deploy-rejected"), "w") as fh:
                fh.write(main.strip() + "\n")
    except OSError as e:
        print(f"[fix] couldn't mark the rollback for the deploy: {e}")


def _read_state(name: str) -> str:
    try:
        with open(os.path.join(_state_dir(), name)) as fh:
            return fh.read().strip()
    except (OSError, UnicodeDecodeError):
        return ""


def _deploy_running(root: str) -> bool:
    """Does a scripts/pi-deploy.sh hold its lock (on the repo folder itself)?"""
    try:
        fd = os.open(root, os.O_RDONLY)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return False
    except OSError:
        return True
    finally:
        os.close(fd)                       # lets go of the lock too


def pending_deploy() -> dict | None:
    """main's newest commit when scripts/pi-deploy.sh hasn't fully applied it: rolled back, or cut off
    halfway (⬆️ Update after a rollback only brings the code). None when there's nothing to retry, or
    this Pi never deployed by itself."""
    root, _ = _repo()
    applied = _read_state("pi-deploy-applied")
    if not root or not applied:
        return None
    rc, main = _run(["git", "rev-parse", f"origin/{MAIN_BRANCH}"], root)
    main = main.strip()
    if rc != 0 or main == applied:
        return None
    if _run(["git", "merge-base", "--is-ancestor", applied, main], root)[0] != 0:
        return None
    _, what = _run(["git", "log", "-1", "--format=%h %s", main], root)
    _, was = _run(["git", "log", "-1", "--format=%h %s", applied], root)
    return {"root": root, "sha": main, "what": what.strip()[:80], "was": was.strip()[:80],
            "rejected": _read_state("pi-deploy-rejected") == main}


def retry_ask() -> tuple[bool, str]:
    """(can retry, the question for the confirm screen)."""
    p = pending_deploy()
    if not p:
        return False, "✅ Nothing to retry: main's newest commit is fully applied."
    if _deploy_running(p["root"]):
        return False, "⏳ A deploy is running right now. You get a message when it ends."
    why = "It was rolled back." if p["rejected"] else "Its deploy didn't finish."
    return True, (f"🔁 Deploy main's newest commit again?\n\n"
                  f"retry: <code>{html.escape(p['what'])}</code>\n"
                  f"fully applied now: <code>{html.escape(p['was'])}</code>\n\n"
                  f"<i>{why} This is the full update: code, containers and whatever needs a restart, this bot "
                  "included. The health check stays on, so it rolls back again if something breaks.</i>")


def retry_deploy() -> tuple[bool, str]:
    """Run scripts/pi-deploy.sh again for the commit it rolled back or didn't finish. It runs as a unit of
    its own: a deploy restarts the bot, and systemd then kills everything the bot started."""
    can, text = retry_ask()
    if not can:
        return False, text
    p = pending_deploy()
    if not p:
        return False, "✅ Nothing to retry: main's newest commit is fully applied."
    # without these marks the script tries the commit again, and reports a failure it already sent once
    held = {}
    for name in ("pi-deploy-rejected", "pi-deploy-last-error"):
        held[name] = _read_state(name)
        try:
            os.remove(os.path.join(_state_dir(), name))
        except FileNotFoundError:
            pass
        except OSError as e:
            return False, f"Couldn't clear the rollback mark: {html.escape(str(e))}"
    cmd = ["env", f"XDG_RUNTIME_DIR=/run/user/{os.getuid()}",
           "systemd-run", "--user", "--quiet", "--collect", "--unit=pi-deploy-retry", "--nice=10",
           "-p", "UMask=0022", "-p", "RuntimeMaxSec=2700", f"--working-directory={p['root']}",
           f"--setenv=PI_REPO_DIR={p['root']}"]
    if os.environ.get("XDG_STATE_HOME"):
        cmd.append(f"--setenv=XDG_STATE_HOME={os.environ['XDG_STATE_HOME']}")
    rc, out = _run([*cmd, "/bin/bash", os.path.join(p["root"], "scripts", "pi-deploy.sh")], p["root"])
    if rc != 0:
        for name, value in held.items():
            if value:
                with open(os.path.join(_state_dir(), name), "w") as fh:
                    fh.write(value + "\n")
        return False, f"❌ Couldn't start the deploy:\n<pre>{html.escape(redact(out)[-600:])}</pre>"
    return True, (f"🔁 Deploying <code>{html.escape(p['what'])}</code> again. It takes a few minutes, and the bot "
                  "may restart. You get a message with the result.\n"
                  "<i>Log: journalctl --user -u pi-deploy-retry</i>")


def rollback_ask() -> tuple[bool, str]:
    """(can roll back, the question for the confirm screen)."""
    root, _ = _repo()
    if root:
        t = rollback_target(root)
        if not t:
            return False, "Nothing to go back to: this checkout has no earlier update on record."
        return True, (f"⏪ Go back <b>{t['commits']} commit(s)</b>, to the code before the last update?\n\n"
                      f"now: <code>{html.escape(t['now'])}</code>\n"
                      f"back to: <code>{html.escape(t['was'])}</code>\n\n"
                      "<i>Only the code changes, then the bot restarts; containers stay as they are. "
                      "Automatic updates wait for the next merge. ⬆️ Update brings the newest code back.</i>")
    backups = sorted(glob.glob(os.path.join(BACKUP_DIR, "*")))
    if not backups:
        return False, "No backup yet — one is made before every ⬆️ update."
    return True, f"⏪ Restore the code from <b>{os.path.basename(backups[-1])}</b> and restart?"


def rollback() -> tuple[bool, str]:
    root, _ = _repo()
    if root:                                # a git checkout: one update back, whoever made that update
        t = rollback_target(root)
        if not t:
            return False, "Nothing to go back to: this checkout has no earlier update on record."
        rc, out = _run(["git", "status", "--porcelain", "--untracked-files=no"], root)
        if out.strip():
            return False, ("Local code changes on the Pi block the rollback:\n"
                           f"<pre>{html.escape(out[:600])}</pre>Commit or stash them first.")
        rc, out = _run(["git", "reset", "--hard", t["sha"]], root)
        if rc != 0:
            return False, f"git reset failed:\n<pre>{html.escape(out[-600:])}</pre>"
        _, src_dir = _repo()
        if os.path.realpath(src_dir) != os.path.realpath(BOT_DIR):   # the bot runs from a copy of the files
            for f in _bot_files(src_dir):
                shutil.copy2(f, BOT_DIR)
        _hold_deploys(root, t["sha"])
        return True, (f"⏪ Rolled back {t['commits']} commit(s), to <code>{html.escape(t['was'])}</code>. "
                      "Automatic updates wait for the next merge.")
    backups = sorted(glob.glob(os.path.join(BACKUP_DIR, "*")))
    if not backups:
        return False, "No backup yet — backups are made before every ⬆️ update."
    b = backups[-1]
    root, src_dir = _repo()
    head_file = os.path.join(b, "HEAD")
    if root and os.path.exists(head_file):
        rc, out = _run(["git", "reset", "--hard", open(head_file).read().strip()], root)
        if rc != 0:
            return False, f"git reset failed:\n<pre>{html.escape(out[-600:])}</pre>"
    for f in glob.glob(os.path.join(b, "*.py")):
        shutil.copy2(f, BOT_DIR)
    shutil.rmtree(b, ignore_errors=True)
    return True, f"⏪ Rolled back to the code from {os.path.basename(b)}."


# =============================================================
# 🩺 self-test
# =============================================================
def self_test() -> list[str]:
    import torrent2 as torrent
    out = []
    try:
        if torrent.offsite_only():      # the offsite box's qBittorrent is the one to test
            v = torrent._get_offsite_qbit().version()
            n = len(torrent.qbit_downloads(category=""))
            out.append(f"✅ Offsite box qBittorrent {html.escape(v)} · {n} torrent(s)")
        else:
            v = torrent._get_qbit().version()
            n = len(torrent.qbit_downloads(category=""))
            out.append(f"✅ qBittorrent {html.escape(v)} · {n} torrent(s)")
    except Exception as e:
        out.append(f"❌ {'Offsite box ' if torrent.offsite_only() else ''}qBittorrent: "
                   f"{html.escape(redact(str(e))[:150])}")
    try:
        ok, msg = torrent.jackett_ping()
        out.append(("✅" if ok else "❌") + f" Jackett: {html.escape(redact(msg)[:150])}")
    except Exception as e:
        out.append(f"❌ Jackett: {html.escape(redact(str(e))[:150])}")
    try:
        torrent._tvmaze_get("/shows/1")
        out.append("✅ TVmaze reachable")
    except Exception as e:
        out.append(f"⚠️ TVmaze: {html.escape(str(e)[:100])}")
    try:
        st = shutil.disk_usage(BOT_DIR)
        out.append(f"{'✅' if st.free > 500e6 else '⚠️'} Bot disk free: {st.free / 1e9:.1f} GB")
    except Exception:
        pass
    bad = _compile_all(BOT_DIR)
    out.append("✅ All bot files compile" if not bad else f"❌ Compile errors:\n<pre>{html.escape(bad[:600])}</pre>")
    up = int(time.time() - STARTED_AT)
    out.append(f"⏱ Up {up // 3600}h{(up % 3600) // 60:02d}m · {len(_ERRORS)} error(s) since start")
    return out


# =============================================================
# 📝 bug reports
# =============================================================
def _report_body(text: str, err: dict | None) -> str:
    parts = [f"**Reported from Telegram via /fix** — {datetime.now():%Y-%m-%d %H:%M}",
             f"Build: `{build_info()}`", "", "### What happened", text or "(no description)"]
    if err:
        parts += ["", f"### Error: `{err['type']}` at `{err['where']}`",
                  f"Trigger: {err['trigger']}", "```", err["tb"][-2500:], "```"]
    else:
        recent = list(_ERRORS)[-3:]
        if recent:
            parts += ["", "### Recent errors"]
            for e in recent:
                parts += [f"- `{e['type']}` at `{e['where']}` ({e['trigger']}): {e['msg'][:150]}"]
    parts += ["", "### Last log lines", "```", "\n".join(recent_log(60)), "```"]
    return redact("\n".join(parts))


def file_report(text: str, err: dict | None = None) -> tuple[str, str]:
    """Returns (local_path, issue_url_or_error)."""
    os.makedirs(REPORT_DIR, exist_ok=True)
    body = _report_body(text, err)
    title = (text or (f"{err['type']} at {err['where']}" if err else "Bug report"))[:80]
    path = os.path.join(REPORT_DIR, f"{datetime.now():%Y%m%d-%H%M%S}.md")
    with open(path, "w") as fh:
        fh.write(f"# {title}\n\n{body}\n")
    if not (GITHUB_TOKEN and GITHUB_REPO):
        return path, ""
    try:
        req = urllib.request.Request(
            f"https://api.github.com/repos/{GITHUB_REPO}/issues",
            data=json.dumps({"title": f"[bot] {title}", "body": body, "labels": ["bug", "from-bot"]}).encode(),
            headers={"Authorization": f"Bearer {GITHUB_TOKEN}", "Accept": "application/vnd.github+json",
                     "User-Agent": "gsbot-fix"}, method="POST")
        with urllib.request.urlopen(req, timeout=20) as r:
            return path, json.loads(r.read()).get("html_url", "")
    except Exception as e:
        return path, f"GitHub issue failed: {e}"


# =============================================================
# 🎛 UI
# =============================================================
def _is_owner(update: Update) -> bool:
    u = update.effective_user
    return bool(OWNER_ID) and u is not None and u.id == OWNER_ID


def _deploy_line() -> str:
    """When the Pi last auto-updated (pi-deploy.sh writes deploy_state.json)."""
    try:
        with open(os.path.join(BOT_DIR, "deploy_state.json")) as f:
            st = json.load(f)
        mins = int((time.time() - float(st.get("ts") or 0)) / 60)
        ago = f"{mins}m" if mins < 120 else f"{mins // 60}h" if mins < 2880 else f"{mins // 1440}d"
        return f"🚀 Last auto-update: <code>{html.escape(str(st.get('new', ''))[:7])}</code>, {ago} ago"
    except (OSError, ValueError, TypeError):
        return "🚀 Auto-update: no deploy recorded yet (see README → Auto-update the Pi on merge)"


def _hermes_line() -> str:
    try:
        import hermes
    except Exception:  # noqa: BLE001
        return ""
    if not hermes.URL:
        return "🤖 Hermes: not set up (HERMES_URL)"
    return "🤖 Hermes: ✅ online" if hermes.is_up() else "🤖 Hermes: ❌ offline (PC off or minikube down)"


def _menu() -> tuple[str, InlineKeyboardMarkup]:
    errs = list(_ERRORS)
    lines = ["🛠 <b>Fix &amp; maintenance</b>", f"<i>Build: {html.escape(build_info())}</i>",
             _deploy_line()]
    h = _hermes_line()
    if h:
        lines.append(h)
    lines.append("")
    if errs:
        lines.append(f"🐞 <b>{len(errs)} error(s)</b> since start — latest:")
        for e in errs[-3:][::-1]:
            age = int((time.time() - e["ts"]) / 60)
            lines.append(f"• <code>{html.escape(e['type'])}</code> {html.escape(e['where'])} · {age}m ago")
    else:
        lines.append("✅ No errors since the bot started.")
    if not OWNER_ID:
        lines += ["", "⚠️ Set <code>TELEGRAM_ALLOWED_USER_ID</code> to enable update / restart / rollback."]
    lines += ["", "<i>Merges to main deploy by themselves (in seconds, 5 min at the latest), so ⬆️ Update "
              "is only for when auto-update is off. To report a bug: <code>/fix what broke</code>.</i>"]
    rows = [
        [InlineKeyboardButton("🩺 Hermes: check the Pi", callback_data="fx:H"),
         InlineKeyboardButton("🚑 Hermes: explain error", callback_data="fx:X")],
        [InlineKeyboardButton("🐞 Errors", callback_data="fx:E"),
         InlineKeyboardButton("📜 Live log", callback_data="fx:L"),
         InlineKeyboardButton("✅ Self-test", callback_data="fx:T")],
        [InlineKeyboardButton("📰 What's new", callback_data="fx:W"),
         InlineKeyboardButton(f"⬆️ Update ({MAIN_BRANCH})", callback_data="fx:u:m")],
        [InlineKeyboardButton("🔄 Restart bot", callback_data="fx:R"),
         InlineKeyboardButton("⏪ Rollback", callback_data="fx:B")],
    ]
    if TEST_BRANCH:
        rows[2].append(InlineKeyboardButton("🧪 Test branch", callback_data="fx:u:t"))
    pending = pending_deploy()
    if pending:
        lines.insert(3, f"⚠️ {'Rolled back' if pending['rejected'] else 'Not fully applied'}: "
                        f"<code>{html.escape(pending['what'])}</code>")
        rows.insert(0, [InlineKeyboardButton("🔁 Retry the deploy", callback_data="fx:D")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def _back() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ /fix menu", callback_data="fx:M")]])


async def fix_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if OWNER_ID and not _is_owner(update):
        return
    text = " ".join(context.args).strip()
    if text:
        path, issue = await asyncio.to_thread(file_report, text)
        msg = f"📝 <b>Bug report saved</b>\n<code>{html.escape(os.path.relpath(path, BOT_DIR))}</code>"
        if issue.startswith("http"):
            msg += f"\n🔗 GitHub issue: {html.escape(issue)}"
        elif issue:
            msg += f"\n⚠️ {html.escape(issue[:200])}"
        else:
            msg += "\n<i>(set GITHUB_TOKEN to also open a GitHub issue automatically)</i>"
        await update.message.reply_text(msg, parse_mode="HTML", disable_web_page_preview=True)
        return
    t, kb = await asyncio.to_thread(_menu)
    await update.message.reply_text(t, parse_mode="HTML", reply_markup=kb)


async def _edit(query, text: str, kb=None):
    try:
        await query.edit_message_text(text[:4000], parse_mode="HTML", reply_markup=kb,
                                      disable_web_page_preview=True)
    except TelegramError:
        await query.message.reply_text(text[:4000], parse_mode="HTML", reply_markup=kb,
                                       disable_web_page_preview=True)


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    try:
        await query.answer()
    except TelegramError:
        pass
    if OWNER_ID and not _is_owner(update):
        return
    parts = (query.data or "").split(":")
    act = parts[1] if len(parts) > 1 else "M"
    errs = list(_ERRORS)
    danger = act in ("u", "U", "R", "B", "BB", "D", "DD")
    if danger and not OWNER_ID:
        await _edit(query, "⚠️ Set <code>TELEGRAM_ALLOWED_USER_ID</code> first — "
                           "update/retry/restart/rollback are owner-only.", _back())
        return

    if act == "M":
        t, kb = await asyncio.to_thread(_menu)
        await _edit(query, t, kb)
    elif act in ("H", "X"):
        await _ask_hermes(query, context, act, parts, errs)
    elif act == "W":
        try:
            import deploynews
        except Exception:  # noqa: BLE001
            await _edit(query, "📰 deploynews isn't installed.", _back())
            return
        await _edit(query, "📰 Putting it together…")
        st = deploynews._load(deploynews.STATE_FILE, {})
        if not st.get("new"):
            head = deploynews._git("rev-parse", "HEAD").strip()
            st = {"old": deploynews._git("rev-parse", "HEAD~10").strip() or head, "new": head,
                  "done": [], "ts": time.time()}
        text, kb = await deploynews.build(st)
        rows = list(kb.inline_keyboard) if kb else []
        rows.append([InlineKeyboardButton("⬅️ /fix menu", callback_data="fx:M")])
        await _edit(query, text, InlineKeyboardMarkup(rows))
    elif act == "E":
        if not errs:
            await _edit(query, "✅ No errors since start.", _back())
            return
        rows = [[InlineKeyboardButton(f"{e['type']} · {e['where']}"[:60], callback_data=f"fx:e:{i}")]
                for i, e in list(enumerate(errs))[-8:][::-1]]
        rows.append([InlineKeyboardButton("⬅️ /fix menu", callback_data="fx:M")])
        await _edit(query, "🐞 <b>Errors since start</b> (newest first)", InlineKeyboardMarkup(rows))
    elif act == "e" and len(parts) > 2:
        try:
            e = errs[int(parts[2])]
        except (ValueError, IndexError):
            await _edit(query, "That error is gone (bot restarted?).", _back())
            return
        when = datetime.fromtimestamp(e["ts"]).strftime("%H:%M:%S")
        text = (f"🐞 <b>{html.escape(e['type'])}</b> at <code>{html.escape(e['where'])}</code>\n"
                f"<i>{when} · after {html.escape(e['trigger'])}</i>\n"
                f"{html.escape(e['msg'], quote=False)}\n\n<pre>{html.escape(e['tb'][-2600:], quote=False)}</pre>")
        await _edit(query, text, InlineKeyboardMarkup([
            [InlineKeyboardButton("🚑 Ask Hermes", callback_data=f"fx:X:{parts[2]}"),
             InlineKeyboardButton("📝 Report it", callback_data=f"fx:r:{parts[2]}")],
            [InlineKeyboardButton("⬅️ Errors", callback_data="fx:E")]]))
    elif act == "r" and len(parts) > 2:
        try:
            e = errs[int(parts[2])]
        except (ValueError, IndexError):
            e = None
        path, issue = await asyncio.to_thread(file_report, "", e)
        msg = f"📝 Report saved: <code>{html.escape(os.path.relpath(path, BOT_DIR))}</code>"
        if issue.startswith("http"):
            msg += f"\n🔗 {html.escape(issue)}"
        elif issue:
            msg += f"\n⚠️ {html.escape(issue[:200])}"
        await _edit(query, msg, _back())
    elif act == "L":
        lines = recent_log(45)
        body = "\n".join(lines)[-3500:] or "(empty)"
        await _edit(query, f"📜 <b>Live log</b> (last {len(lines)} lines)\n<pre>{html.escape(body)}</pre>",
                    InlineKeyboardMarkup([[InlineKeyboardButton("🔄 Refresh", callback_data="fx:L"),
                                           InlineKeyboardButton("⬅️ Menu", callback_data="fx:M")]]))
    elif act == "T":
        await _edit(query, "🩺 Running self-test…")
        res = await asyncio.to_thread(self_test)
        await _edit(query, "🩺 <b>Self-test</b>\n\n" + "\n".join(res), _back())
    elif act == "u" and len(parts) > 2:
        branch = MAIN_BRANCH if parts[2] == "m" or not TEST_BRANCH else TEST_BRANCH
        await _edit(query, f"🔎 Checking <code>{html.escape(branch)}</code> on GitHub…")
        ok, text = await asyncio.to_thread(check_updates, branch)
        rows = []
        if ok and "new commit" in text:
            rows.append([InlineKeyboardButton("✅ Install + restart", callback_data=f"fx:U:{parts[2]}")])
        rows.append([InlineKeyboardButton("⬅️ /fix menu", callback_data="fx:M")])
        await _edit(query, text, InlineKeyboardMarkup(rows))
    elif act == "U" and len(parts) > 2:
        branch = MAIN_BRANCH if parts[2] == "m" or not TEST_BRANCH else TEST_BRANCH
        await _edit(query, "⬆️ Installing… (backup → pull → compile check)")
        ok, text = await asyncio.to_thread(apply_update, branch)
        if not ok:
            await _edit(query, text, _back())
            return
        await _edit(query, text + "\n\n🔄 Restarting — say /fix in ~15s to check it came back.")
        request_restart(context)
    elif act == "R":
        await _edit(query, "🔄 Restart the bot now?", InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ Yes, restart", callback_data="fx:RR"),
             InlineKeyboardButton("↩️ No", callback_data="fx:M")]]))
    elif act == "RR":
        await _edit(query, "🔄 Restarting… back in ~15s.")
        request_restart(context)
    elif act == "B":
        can, question = await asyncio.to_thread(rollback_ask)
        if not can:
            await _edit(query, question, _back())
            return
        await _edit(query, question,
                    InlineKeyboardMarkup([[InlineKeyboardButton("✅ Roll back", callback_data="fx:BB"),
                                           InlineKeyboardButton("↩️ No", callback_data="fx:M")]]))
    elif act == "D":
        can, question = await asyncio.to_thread(retry_ask)
        await _edit(query, question, InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ Yes, deploy it", callback_data="fx:DD"),
             InlineKeyboardButton("↩️ No", callback_data="fx:M")]]) if can else _back())
    elif act == "DD":
        _, text = await asyncio.to_thread(retry_deploy)
        await _edit(query, text, _back())
    elif act == "BB":
        ok, text = await asyncio.to_thread(rollback)
        if not ok:
            await _edit(query, text, _back())
            return
        await _edit(query, text + "\n🔄 Restarting…")
        request_restart(context)


async def _ask_hermes(query, context, act: str, parts: list[str], errs: list[dict]) -> None:
    """🩺 a read-only health check of the Pi, or 🚑 Hermes explains the bot's latest error."""
    try:
        import hermes
    except Exception:  # noqa: BLE001
        await _edit(query, "🤖 Hermes isn't installed in this bot.", _back())
        return
    if not hermes.URL or not await asyncio.to_thread(hermes.is_up):
        await _edit(query, "🤖 Hermes is offline (PC off, or minikube/port-forward down). "
                           "Try ✅ Self-test instead.", _back())
        return
    if act == "H":
        prompt = ("The owner tapped 'check the Pi' in the bot's /fix menu. Do a quick read-only health check of "
                  "the pi with ssh_diagnose hardware, then containers if anything looks off. Report in 3-5 short "
                  "lines with the real numbers, and say plainly if everything is fine. Don't change anything.")
        note = "🩺 Hermes is checking the Pi…"
    else:
        if not errs:
            await _edit(query, "✅ No errors since the bot started, nothing to explain.", _back())
            return
        e = errs[-1]
        if len(parts) > 2 and parts[2].isdigit() and int(parts[2]) < len(errs):
            e = errs[int(parts[2])]
        logs = "\n".join(recent_log(25))[-2500:]
        prompt = ("This Python error happened in the owner's Telegram bot (gsbot, python-telegram-bot, on the Pi). "
                  "Explain in 3-5 short lines what most likely caused it, quoting the exact file and line from "
                  "the traceback, and what would fix it (a code change, a missing setting in .env, or a service "
                  "that is down). Don't run commands unless one read-only check clearly helps.\n\n"
                  f"Error: {e['type']}: {e['msg']}\nWhere: {e['where']}\nAfter: {e['trigger']}\n"
                  f"Traceback:\n{e['tb'][-2500:]}\n\nBot log just before:\n{logs}")
        note = f"🚑 Hermes is looking at <code>{html.escape(e['type'])}</code>…"
    await _edit(query, note, _back())
    chat = query.message.chat_id
    context.chat_data.pop("hermes_ctx", None)
    context.application.create_task(hermes._queued(context.bot, context.application, chat, context.chat_data,
                                                   hermes._message(prompt, None)))


RESTART_GRACE_SECONDS = 20
_reexec_lock = threading.Lock()


def request_restart(context) -> None:
    """Stop polling cleanly (so Telegram marks this update as handled and we
    don't restart-loop), then gsbot2.main() re-execs the process.

    python-telegram-bot's shutdown waits for every background task started
    with create_task (live /downloads view: up to 15 min, /dl tracking: up to
    10 min, /claude sessions…). Polling is already off by then, so the bot
    looked frozen until they ended. Cancel them, and re-exec anyway if
    shutdown still hangs after RESTART_GRACE_SECONDS."""
    global RESTART_REQUESTED
    RESTART_REQUESTED = True
    with open(os.path.join(BOT_DIR, ".fix_restarted"), "w") as fh:
        fh.write(str(OWNER_ID))
    app = context.application
    app.stop_running()
    try:
        current = asyncio.current_task()
    except RuntimeError:
        current = None
    tasks = getattr(app, "_Application__create_task_tasks", None) or set()
    n = 0
    for t in list(tasks):
        if t is not current and not t.done():
            t.cancel()
            n += 1
    if n:
        print(f"[fix] cancelled {n} background task(s) so the restart doesn't wait for them")
    timer = threading.Timer(RESTART_GRACE_SECONDS, _force_reexec)
    timer.daemon = True
    timer.start()


def _force_reexec() -> None:
    print(f"[fix] shutdown still running after {RESTART_GRACE_SECONDS}s — restarting anyway")
    _reexec()


def _reexec() -> bool:
    if not _reexec_lock.acquire(blocking=False):
        return False  # the other path is already re-executing
    print("[fix] restarting process…")
    sys.stdout.flush()
    sys.stderr.flush()
    os.execv(sys.executable, [sys.executable] + sys.argv)
    return True  # not reached


def maybe_reexec() -> None:
    if RESTART_REQUESTED and not _reexec():
        # the watchdog thread is mid-execv: don't let the interpreter exit under it
        while True:
            time.sleep(1)


async def _announce_back(context) -> bool | None:
    flag = os.path.join(BOT_DIR, ".fix_restarted")
    if not os.path.exists(flag):
        return
    if OWNER_ID:
        try:
            await context.bot.send_message(OWNER_ID, f"✅ Bot is back · <code>{html.escape(build_info())}</code>",
                                           parse_mode="HTML")
        except TelegramError as e:
            print(f"[fix] \"Bot is back\" not sent: {e}")
            return False              # the flag stays: tried again
    try:
        os.remove(flag)
    except OSError:
        pass
    return None


def register(app) -> None:
    app.add_handler(CallbackQueryHandler(on_callback, pattern=r"^fx:"))
    app.add_handler(CommandHandler("fix", fix_cmd))
    if app.job_queue:
        freezeguard.run_at_start(app.job_queue, _announce_back, when=3, name="fix_back")
    print(f"✅ /fix registered  (owner={OWNER_ID or 'unset'}, build={build_info()})")
