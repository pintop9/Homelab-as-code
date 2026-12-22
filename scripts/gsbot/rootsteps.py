"""
🔐 rootsteps.py — sudo steps on the Pi that run after your tap  (/steps)
=================================================================
Some merges need a root step on the Pi (re-install a timer, restart the deploy webhook…). Instead
of you typing sudo, the bot asks:

  🔐 Root step for the Pi
  Restart the deploy webhook so it runs its new code
  Runs: systemctl restart pi-github-webhook
  At: abc1234 (main) · first run
  Undo: Nothing to undo: it only restarts the service
  [▶️ Run]  [Not now]

▶️ Run sends "run <step> <commit>" to the root service on the Pi (/run/pi-steps.sock, set up once
with `sudo bash scripts/install-pi-steps.sh`), which checks the step against scripts/steps/steps.tsv
as committed at that commit and runs it. The card then shows ✅ or ❌ and the last lines of output
(anything that looks like a secret hidden). The full log stays on the Pi: /var/log/pi-steps (root).

Where asks come from
  • after a deploy: deploy_state.json (pi-deploy.sh) gives old..new; every step whose `when` regex
    matches a changed file is asked, once per deploy;
  • after a deploy, also every installer it changed (scripts/install-*.sh, scripts/ci/install-*.sh)
    that has no row: the card runs `sudo bash <file>` with no flags (pi_step_run.py, file-… ids);
  • /steps: every Pi step, to run by hand (a second tap on the card runs it).
  Nothing else can start a step: not a PR, an issue, Hermes or CI. Steps of host `env` are never run:
  the card says what to add to .env, that part stays yours.

If main moves on before you tap and the step changed in between, the card asks again with the new
commit instead of running. The card also says when the step's script changed since its last run.

Env
  PI_STEPS_SOCK   the runner's socket (default /run/pi-steps.sock)
  ROOT_STEPS      on/off: ask after deploys (default on; /steps works either way)

Callback prefix "rs:"  ·  rs:run:<id> · rs:no:<id> · rs:ask:<id> · rs:ok:<id> · rs:list
"""
from __future__ import annotations

import asyncio
import html
import importlib.util
import json
import os
import re
import subprocess
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


OWNER_ID = int(_env("TELEGRAM_ALLOWED_USER_ID", "0") or "0")
SOCK = _env("PI_STEPS_SOCK", "/run/pi-steps.sock")
ENABLED = _env("ROOT_STEPS", "on").lower() != "off"
STATE_FILE = os.path.join(HERE, "rootsteps_state.json")
DEPLOY_STATE = os.path.join(HERE, "deploy_state.json")
CATALOG = "scripts/steps/steps.tsv"
RUN_LIMIT = 150 * 60          # the runner's own cap (a step ≤ 120 min + a deploy wait)
_SHA = re.compile(r"^[0-9a-f]{40}$")
_ID = re.compile(r"^[a-z0-9][a-z0-9-]{1,47}$")


def _load_runner():
    """scripts/steps/pi_step_run.py: the catalog parser and redact() the root runner uses.
    None when the bot runs outside the repo (tgsim's copy): /steps then lists nothing."""
    path = os.path.join(REPO_ROOT, "scripts", "steps", "pi_step_run.py")
    try:
        spec = importlib.util.spec_from_file_location("pi_step_run", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    except (OSError, SyntaxError, AttributeError) as e:
        print(f"[rootsteps] no step list here ({type(e).__name__}): /steps lists nothing")
        return None


runner = _load_runner()


def _redact(text: str) -> str:
    return runner.redact(text) if runner else text


# ---------------------------------------------------------------------------------------------
# git and state

def _git(*args: str) -> tuple[int, str]:
    try:
        p = subprocess.run(["git", "-C", REPO_ROOT, *args], capture_output=True, text=True, timeout=30)
        return p.returncode, p.stdout
    except Exception:  # noqa: BLE001
        return 1, ""


def head() -> str:
    rc, out = _git("rev-parse", "HEAD")
    out = out.strip()
    return out if rc == 0 and _SHA.match(out) else ""


def catalog_at(commit: str) -> dict[str, dict]:
    if not runner:
        return {}
    rc, out = _git("show", f"{commit}:{CATALOG}")
    return runner.parse_catalog(out) if rc == 0 else {}


def step_paths(step: dict) -> list[str]:
    """The files that make up a step: the catalog, and its script when it has one."""
    paths = [CATALOG]
    first = (step.get("command") or "").split()[:1]
    if step.get("host") == "pi" and first and first[0] != "systemctl":
        paths.append(first[0])
    return paths


def changed_between(a: str, b: str, step: dict) -> bool:
    if a == b:
        return False
    rc, _ = _git("diff", "--quiet", a, b, "--", *step_paths(step))
    return rc != 0


def load_state() -> dict:
    try:
        with open(STATE_FILE) as f:
            st = json.load(f)
        if isinstance(st, dict):
            st.setdefault("pending", {})
            st.setdefault("last", {})
            return st
    except (OSError, ValueError):
        pass
    return {"seen": "", "pending": {}, "last": {}}


def save_state(st: dict) -> None:
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f)
    os.replace(tmp, STATE_FILE)


def asks_after_deploy(st: dict) -> list[tuple[str, str]]:
    """New (step id, commit) asks from deploy_state.json; marks the deploy seen in st."""
    try:
        with open(DEPLOY_STATE) as f:
            dep = json.load(f)
    except (OSError, ValueError):
        return []
    old, new = str(dep.get("old", "")), str(dep.get("new", ""))
    if not (_SHA.match(old) and _SHA.match(new)) or st.get("seen") == new:
        return []
    st["seen"] = new
    rc, out = _git("diff", "--name-only", old, new)
    if rc != 0 or not runner:
        return []
    ids = runner.asks_for_changes(catalog_at(new), out.split())
    return [(sid, new) for sid in ids]


# ---------------------------------------------------------------------------------------------
# the card

def last_run_note(st: dict, step: dict, commit: str) -> str:
    last = st.get("last", {}).get(step["id"])
    if not last:
        return "first run"
    when = time.strftime("%d %b", time.localtime(last.get("ts", 0)))
    if changed_between(last.get("commit", ""), commit, step):
        return f"⚠️ changed since its last run ({when})"
    return f"unchanged since its last run ({when})"


def card(st: dict, step: dict, commit: str, note: str = "") -> tuple[str, list[list[tuple[str, str]]]]:
    """(HTML text, button rows as (label, callback data))."""
    e = html.escape
    if step["host"] == "env":
        text = (f"✍️ <b>A setting for you to add</b>\n{e(step['title'])}\n\n"
                f"In <code>scripts/gsbot/.env</code>: <code>{e(step['command'])}=…</code>\n"
                f"This one is yours to add, I don't edit .env.")
        return text, [[("✅ Done", f"rs:ok:{step['id']}")]]
    lines = ["🔐 <b>Root step for the Pi</b>", e(step["title"]), "",
             f"Runs: <code>{e(step['command'])}</code>",
             f"At: <code>{commit[:7]}</code> (main) · {e(last_run_note(st, step, commit))}",
             f"Undo: {e(step['undo'])}"]
    if note:
        lines += ["", note]
    return "\n".join(lines), [[("▶️ Run", f"rs:run:{step['id']}"), ("Not now", f"rs:no:{step['id']}")]]


def _markup(rows):
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    if not rows:
        return None
    return InlineKeyboardMarkup([[InlineKeyboardButton(lbl, callback_data=data) for lbl, data in r] for r in rows])


async def _send_card(bot, st: dict, sid: str, commit: str, note: str = "") -> None:
    step = runner.step_for(catalog_at(commit), sid) if runner else None
    if not step:
        return
    text, rows = card(st, step, commit, note)
    msg = await bot.send_message(OWNER_ID, text, parse_mode="HTML", reply_markup=_markup(rows))
    st["pending"][sid] = {"commit": commit, "ts": time.time(), "msg": [msg.chat_id, msg.message_id]}


# ---------------------------------------------------------------------------------------------
# talking to the root runner

async def ask_runner(line: str, on_line=None, timeout: float = RUN_LIMIT) -> list[str]:
    """Send one request line, return every answer line (on_line(line) is awaited for each)."""
    reader, writer = await asyncio.wait_for(asyncio.open_unix_connection(SOCK), timeout=10)
    out: list[str] = []
    try:
        writer.write((line + "\n").encode())
        await writer.drain()
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        while True:
            raw = await asyncio.wait_for(reader.readline(), timeout=max(1, end - loop.time()))
            if not raw:
                break
            ln = raw.decode("utf-8", "replace").rstrip("\n")
            out.append(ln)
            if on_line:
                await on_line(ln)
    finally:
        writer.close()
    return out


def summarize(lines: list[str]) -> tuple[bool, str]:
    """(ok, HTML) from the runner's answer: the result line and the last output lines."""
    e = html.escape
    if lines and lines[-1].startswith("ERR "):
        return False, f"❌ Not run: {e(lines[-1][4:])}"
    res = lines[-1] if lines and lines[-1].startswith("RESULT ") else ""
    body = [_redact(ln) for ln in lines if not ln.startswith("RESULT ")][-12:]
    tail = "\n".join(body)[-1500:]
    if not res:
        head_ = ("❓ The runner stopped answering. The step may still be running on the Pi: "
                 "its log is in /var/log/pi-steps (sudo bash scripts/install-pi-steps.sh --status).")
        ok = False
    else:
        _, rc, secs = (res.split() + ["?", "?"])[:3]
        ok = rc == "0"
        head_ = f"✅ Done in {secs} s" if ok else f"❌ Failed (exit {e(rc)}) after {secs} s"
    return ok, head_ + (f"\n<pre>{e(tail)}</pre>" if tail else "")


async def runner_ready() -> bool:
    try:
        return (await ask_runner("check", timeout=10))[:1] == ["OK ready"]
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------------------------------------------------------
# handlers

def _is_owner(update) -> bool:
    u = getattr(update, "effective_user", None)
    return bool(OWNER_ID and u and u.id == OWNER_ID)


async def deploy_job(context) -> None:
    st = load_state()
    before = st.get("seen")
    asks = await asyncio.to_thread(asks_after_deploy, st)
    if st.get("seen") != before:
        save_state(st)
    if not asks:
        return   # remember the deploy first: a crash below can't make it ask every minute
    for sid, commit in asks:
        try:
            await _send_card(context.bot, st, sid, commit)
        except Exception as e:  # noqa: BLE001
            print(f"[rootsteps] couldn't ask for {sid}: {e}")
    save_state(st)


async def steps_cmd(update, context) -> None:
    if not _is_owner(update):
        return
    text, rows = await _list_screen()
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=_markup(rows))


def _title(cat: dict, sid: str) -> str:
    step = runner.step_for(cat, sid) if runner else None
    return step["title"] if step else sid


async def _list_screen():
    e = html.escape
    st = load_state()
    h = await asyncio.to_thread(head)
    cat = await asyncio.to_thread(catalog_at, h) if h else {}
    ready = await runner_ready()
    lines = ["🔐 <b>Root steps</b>",
             "Runner on the Pi: " + ("✅ ready" if ready else
                                    "❌ not installed yet: run <code>sudo bash scripts/install-pi-steps.sh</code> once")]
    if st["pending"]:
        lines += ["", "<b>Waiting for you</b>"] + [f"• {e(_title(cat, s))}" for s in st["pending"]]
    lines += ["", "<b>Run one by hand</b> (you get its card first)"]
    rows = []
    for sid, step in cat.items():
        if step["host"] == "pi":
            last = st["last"].get(sid)
            mark = "" if not last else (" ✅" if last.get("rc") == 0 else " ❌")
            rows.append([(f"{sid}{mark}", f"rs:ask:{sid}")])
    if not rows:
        lines.append("none")
    for sid, step in cat.items():
        if step["host"] == "env":   # settings for .env: the card says what to add, nothing runs
            rows.append([(f"✍️ {sid}", f"rs:ask:{sid}")])
    return "\n".join(lines), rows


async def on_callback(update, context) -> None:
    q = update.callback_query
    if not _is_owner(update):
        await q.answer()
        return
    parts = (q.data or "").split(":")
    action, sid = (parts + ["", ""])[1:3]
    if action == "list":
        await q.answer()
        text, rows = await _list_screen()
        await q.edit_message_text(text, parse_mode="HTML", reply_markup=_markup(rows))
        return
    if not _ID.match(sid):
        await q.answer()
        return
    st = load_state()
    if action == "ask":
        await q.answer()
        h = await asyncio.to_thread(head)
        if h:
            await _send_card(context.bot, st, sid, h)
            save_state(st)
        return
    if action in ("no", "ok"):
        st["pending"].pop(sid, None)
        save_state(st)
        await q.answer("OK")
        await _edit(q, q.message.text_html + ("\n\n<i>Done, thanks.</i>" if action == "ok" else "\n\n<i>Not now: /steps has it.</i>"))
        return
    if action == "run":
        await _run(q, context, st, sid)


async def _edit(q, text: str, rows=None) -> None:
    try:
        await q.edit_message_text(text[:4000], parse_mode="HTML", reply_markup=_markup(rows))
    except Exception as e:  # noqa: BLE001  (not modified, too old…)
        print(f"[rootsteps] edit: {e}")


async def _run(q, context, st: dict, sid: str) -> None:
    p = st["pending"].get(sid)
    if not p or (p.get("running") and time.time() - p.get("started", 0) < RUN_LIMIT):
        await q.answer("Already running or no longer asked: see /steps", show_alert=True)
        return
    h = await asyncio.to_thread(head)
    commit = p["commit"]
    cat = await asyncio.to_thread(catalog_at, h) if h else {}
    step = runner.step_for(cat, sid) if runner else None
    if not h or not step or step["host"] != "pi":
        st["pending"].pop(sid, None)
        save_state(st)
        await q.answer()
        await _edit(q, q.message.text_html + "\n\n<i>This step is no longer in the list on main.</i>")
        return
    if h != commit and await asyncio.to_thread(changed_between, commit, h, step):
        # main moved on and this step changed: ask again, don't run what you didn't see
        p["commit"] = h
        save_state(st)
        await q.answer("It changed: check it again", show_alert=True)
        text, rows = card(st, step, h, "⚠️ main moved on and this step changed since you were asked. Tap Run again to run it as it is now.")
        await _edit(q, text, rows)
        return
    p["commit"] = commit = h
    p["running"], p["started"] = True, time.time()
    save_state(st)
    await q.answer("Running…")
    base, _ = card(st, step, commit)
    await _edit(q, base + "\n\n⏳ Running…")

    shown = {"t": 0.0}
    lines: list[str] = []

    async def progress(ln: str) -> None:
        lines.append(ln)
        now = time.time()
        if now - shown["t"] > 15:
            shown["t"] = now
            tail = "\n".join(_redact(x) for x in lines[-5:])[-800:]
            await _edit(q, base + f"\n\n⏳ Running…\n<pre>{html.escape(tail)}</pre>")

    try:
        lines = await ask_runner(f"run {sid} {commit}", on_line=progress)
        ok, result = summarize(lines)
    except (FileNotFoundError, ConnectionRefusedError):
        ok, result = False, ("❌ Not run: the runner isn't installed on the Pi yet. Run "
                             "<code>sudo bash scripts/install-pi-steps.sh</code> once, then tap /steps.")
        lines = []
    except Exception as e:  # noqa: BLE001
        ok, result = summarize(lines)
        result += f"\n({html.escape(type(e).__name__)})"
    st = load_state()
    st["pending"].pop(sid, None)
    if lines and any(ln.startswith("RESULT ") for ln in lines):
        rc = next(ln for ln in reversed(lines) if ln.startswith("RESULT ")).split()[1]
        st["last"][sid] = {"commit": commit, "ts": time.time(), "rc": int(rc) if rc.lstrip("-").isdigit() else -1}
    save_state(st)
    await _edit(q, base + "\n\n" + result, None if ok else [[("🔁 Ask again", f"rs:ask:{sid}")]])


def register(app) -> None:
    from telegram.ext import CallbackQueryHandler, CommandHandler
    app.add_handler(CommandHandler("steps", steps_cmd))
    app.add_handler(CallbackQueryHandler(on_callback, pattern=r"^rs:"))
    if ENABLED and app.job_queue:
        app.job_queue.run_repeating(deploy_job, interval=60, first=45, name="root_steps")
    print(f"✅ /steps registered  (asks after deploys {'on' if ENABLED else 'off'})")
