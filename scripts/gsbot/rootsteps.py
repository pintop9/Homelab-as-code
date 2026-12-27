"""
🔐 rootsteps.py — sudo/admin steps on the Pi and the PCs that run after your tap  (/steps)
=================================================================
Some merges need a root step on the Pi (re-install a timer, restart the deploy webhook…), on a PC in
WSL or on Omarchy (re-apply the CI runners' setup) or an Administrator step on a PC's Windows.
Instead of you typing sudo or opening an admin PowerShell, the bot asks:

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

PC steps (host wsl / windows / linux in steps.tsv, for any PC or one: wsl@pad): one card per PC the
step is for. ▶️ Run sends the same "run <step> <commit>" over SSH with that PC's own key
~/.ssh/pc_steps_<pc>_<os>_ed25519, which on the PC can only start the step runner (pc-step.ps1 on Windows,
`sudo -n /usr/local/sbin/pc-step` on Omarchy). Each PC is set up once with pc\\install-pc-steps.ps1
-Name <pc> (Administrator PowerShell) or sudo bash pc/install-pc-steps.sh --name <pc> (Omarchy), which
write ~/.ssh/pc_steps_hosts here: "<pc> <windows|linux> <ip> <port> <user> <mac> <broadcast>". The PC
checks the step against its own copy of the repo (on main, merged, no local edits) and runs it. If
the PC is off, Run wakes it (Wake-on-LAN) and waits up to 30 min; if it starts the other OS (the
gaming PC dual-boots), the card says so and runs nothing. Logs stay on the PC:
C:\\ProgramData\\pc-steps\\logs (Windows), /var/log/pc-steps (WSL, Omarchy).

Steps of host `manual` are never run either: a script a tap can't run (it restarts SSH, needs a token
or runs as you) gets a card that says what to run and where, with a Done button.

Where asks come from
  • after a deploy: deploy_state.json (pi-deploy.sh) gives old..new; every step whose `when` regex
    matches a file changed since the last deploy the bot asked about is asked, once per deploy;
  • after a deploy, also every installer it changed (scripts/install-*.sh, scripts/ci/install-*.sh)
    that has no row: the card runs `sudo bash <file>` with no flags (pi_step_run.py, file-… ids);
  • /steps: every Pi and PC step, to run by hand (a second tap on the card runs it).
  A PR that changes a PC installer must give it a row (a step or a manual one): the scripts tests
  fail otherwise, so a PC script never needs you without a card.
  Nothing else can start a step: not a PR, an issue, Hermes or CI. Steps of host `env` are never run:
  the card says what to add to .env, that part stays yours.

If main moves on before you tap and the step changed in between, the card asks again with the new
commit instead of running. The card also says when the step's script changed since its last run.

Env
  PI_STEPS_SOCK   the runner's socket (default /run/pi-steps.sock)
  PC_STEPS_HOSTS  the PCs (default ~/.ssh/pc_steps_hosts, written by each PC's setup)
  ROOT_STEPS      on/off: ask after deploys (default on; /steps works either way)

Callback prefix "rs:"  ·  rs:run:<key> · rs:no:<key> · rs:ask:<key> · rs:ok:<key> · rs:list · rs:menu:<machine>
(<key> is the step id, or <id>@<pc> for a PC step)
"""
from __future__ import annotations

import asyncio
import html
import importlib.util
import json
import os
import re
import socket
import subprocess
import time
from pathlib import Path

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
PC_HOSTS = ("wsl", "windows", "linux")
SSH_DIR = os.path.expanduser("~/.ssh")
PC_REG = os.path.expanduser(_env("PC_STEPS_HOSTS", os.path.join(SSH_DIR, "pc_steps_hosts")))
PC_KNOWN = os.path.join(SSH_DIR, "pc_known_hosts")
PC_SSH = _env("PC_STEPS_SSH", "ssh")   # tests point this at a fake
PC_NAMES = {"gaming": "the gaming PC", "pad": "NpuLaptop"}
OS_NAMES = {"windows": "Windows", "linux": "Omarchy"}
WAKE_WAIT = 30 * 60           # a Run tap on a PC step waits this long for the PC to wake up
_SHA = re.compile(r"^[0-9a-f]{40}$")
_ID = re.compile(r"^[a-z0-9][a-z0-9-]{1,47}$")
_KEY = re.compile(r"^([a-z0-9][a-z0-9-]{1,47})(?:@([a-z0-9][a-z0-9-]{0,15})?)?$")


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
_PC_RUNNER = os.path.join(REPO_ROOT, "scripts", "steps", "pc_step_run.py")    # next to the bot's own copy


def windows_bundle(commit: str, step: dict) -> bytes:
    """A Windows step goes to pc-step.ps1 with its files on stdin, read from the Pi's own copy of the
    repo at the card's commit (pc_step_run.bundle): the PC's WSL can't be trusted with it, since any
    program there can be root."""
    spec = importlib.util.spec_from_file_location("pc_step_run", _PC_RUNNER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.bundle(Path(REPO_ROOT), commit, step)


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
    if step.get("host") in ("pi", *PC_HOSTS) and first and first[0] != "systemctl":
        paths.append(first[0])
    return paths


def changed_between(a: str, b: str, step: dict) -> bool:
    """The step's row or script changed, or a file its `when` names (what the step installs)."""
    if a == b:
        return False
    rc, out = _git("diff", "--name-only", a, b)
    if rc != 0:
        return True
    paths = step_paths(step)
    when = step.get("when") or ""
    try:
        rx = re.compile(when) if when else None
    except re.error:
        rx = None
    return any(f in paths or (rx and rx.search(f)) for f in out.split())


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
    # deploy_state.json only holds the newest deploy. Two in a row (a merge, then its docs commit a
    # minute later) and the bot, restarting in between, never saw the first: on 2026-12-24 the steps
    # of #483 were never offered. So ask about everything since the deploy last asked about, when
    # that commit is still behind the new one (after a rollback it isn't: then just this deploy).
    seen = str(st.get("seen") or "")
    base = seen if _SHA.match(seen) and _git("merge-base", "--is-ancestor", seen, new)[0] == 0 else old
    st["seen"] = new
    rc, out = _git("diff", "--name-only", base, new)
    if rc != 0 or not runner:
        return []
    ids = runner.asks_for_changes(catalog_at(new), out.split())
    return [(sid, new) for sid in ids]


# ---------------------------------------------------------------------------------------------
# the card

def last_run_note(st: dict, step: dict, commit: str, key: str = "") -> str:
    last = st.get("last", {}).get(key or step["id"])
    if not last:
        return "first run"
    when = time.strftime("%d %b", time.localtime(last.get("ts", 0)))
    if changed_between(last.get("commit", ""), commit, step):
        return f"⚠️ changed since its last run ({when})"
    return f"unchanged since its last run ({when})"


def pc_label(pc: str) -> str:
    return PC_NAMES.get(pc, pc) if pc else "a PC"


def step_key(step: dict, pc: str | None = None) -> str:
    """The card's key: the step id, or <id>@<pc> for a PC step (one card per PC)."""
    return f"{step['id']}@{pc or ''}" if step["host"] in PC_HOSTS else step["id"]


def split_key(key: str) -> tuple[str, str | None]:
    """'<id>@<pc>' → (id, pc); '<id>' → (id, None). ValueError if it isn't a key."""
    m = _KEY.match(key)
    if not m:
        raise ValueError(key)
    return m.group(1), ((m.group(2) or "") if "@" in key else None)


def card(st: dict, step: dict, commit: str, note: str = "", pc: str = "") -> tuple[str, list[list[tuple[str, str]]]]:
    """(HTML text, button rows as (label, callback data)). pc: which PC a PC step's card is for."""
    e = html.escape
    key = step_key(step, pc)
    if step["host"] == "env":
        text = (f"✍️ <b>A setting for you to add</b>\n{e(step['title'])}\n\n"
                f"In <code>scripts/gsbot/.env</code>: <code>{e(step['command'])}=…</code>\n"
                f"This one is yours to add, I don't edit .env.")
        return text, [[("✅ Done", f"rs:ok:{key}")]]
    if step["host"] == "manual":
        where = f" on {e(pc_label(step['pc']))}" if step.get("pc") else ""
        text = (f"🖐 <b>A step for you{where}</b>\n{e(step['title'])}\n\n"
                f"Run this yourself, from the repo folder:\n<code>{e(step['command'])}</code>\n"
                f"Undo: {e(step['undo'])}\nA tap can't run this one, so it stays yours.")
        return text, [[("✅ Done", f"rs:ok:{key}")]]
    label = e(pc_label(pc))
    where = {"pi": "🔐 <b>Root step for the Pi</b>",
             "wsl": f"🔐 <b>Root step in WSL on {label}</b>",
             "windows": f"🛡 <b>Administrator step on Windows on {label}</b>",
             "linux": f"🔐 <b>Root step on Omarchy on {label}</b>"}[step["host"]]
    lines = [where, e(step["title"]), "",
             f"Runs: <code>{e(step['command'])}</code>",
             f"At: <code>{commit[:7]}</code> (main) · {e(last_run_note(st, step, commit, key))}",
             f"Undo: {e(step['undo'])}"]
    if step["host"] in PC_HOSTS:
        lines.append(f"If {label} is off, Run wakes it and waits up to {WAKE_WAIT // 60} min.")
    if note:
        lines += ["", note]
    return "\n".join(lines), [[("▶️ Run", f"rs:run:{key}"), ("Not now", f"rs:no:{key}")]]


def _markup(rows):
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    if not rows:
        return None
    return InlineKeyboardMarkup([[InlineKeyboardButton(lbl, callback_data=data) for lbl, data in r] for r in rows])


async def _send_card(bot, st: dict, sid: str, commit: str, note: str = "", pc: str | None = None) -> None:
    """The step's card; a PC step gets one card per PC it's for (or only `pc`'s)."""
    step = runner.step_for(catalog_at(commit), sid) if runner else None
    if not step:
        return
    pcs = ([pc] if pc is not None else targets(step)) if step["host"] in PC_HOSTS else [""]
    for p in pcs:
        text, rows = card(st, step, commit, note, p)
        msg = await bot.send_message(OWNER_ID, text, parse_mode="HTML", reply_markup=_markup(rows))
        st["pending"][step_key(step, p)] = {"commit": commit, "ts": time.time(), "msg": [msg.chat_id, msg.message_id]}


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


def summarize(lines: list[str], host: str = "pi") -> tuple[bool, str]:
    """(ok, HTML) from the runner's answer: the result line and the last output lines."""
    e = html.escape
    if lines and lines[-1].startswith("ERR "):
        return False, f"❌ Not run: {e(lines[-1][4:])}"
    res = lines[-1] if lines and lines[-1].startswith("RESULT ") else ""
    body = [_redact(ln) for ln in lines if not ln.startswith("RESULT ")][-12:]
    tail = "\n".join(body)[-1500:]
    if not res:
        if host in PC_HOSTS:
            head_ = ("❓ The PC stopped answering. The step may still be running there: its log is in "
                     "C:\\ProgramData\\pc-steps\\logs or /var/log/pc-steps (WSL, Omarchy); "
                     "pc\\install-pc-steps.ps1 -Status or sudo bash pc/install-pc-steps.sh --status shows it.")
        else:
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
# the PCs: ~/.ssh/pc_steps_hosts (each PC's setup writes its line), one locked key per PC, Wake-on-LAN

def pc_registry() -> dict[str, dict[str, dict]]:
    """{pc: {"windows"|"linux": {host, port, user, mac, bcast}}} from PC_REG."""
    out: dict[str, dict[str, dict]] = {}
    try:
        with open(PC_REG) as f:
            for line in f:
                p = line.split()
                if len(p) < 5 or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,15}", p[0]) or p[1] not in OS_NAMES:
                    continue
                if (not re.fullmatch(r"[0-9]{1,5}", p[3]) or not 0 < int(p[3]) < 65536
                        or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,63}", p[4])
                        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}", p[2])):
                    continue
                out.setdefault(p[0], {})[p[1]] = {"host": p[2], "port": int(p[3]), "user": p[4],
                                                  "mac": p[5] if len(p) > 5 else "-",
                                                  "bcast": p[6] if len(p) > 6 else "255.255.255.255"}
    except OSError:
        pass
    return out


def pc_os(kind: str) -> str:
    """Which OS a step kind needs running: linux for Omarchy steps, windows for wsl and windows."""
    return "linux" if kind == "linux" else "windows"


def pc_key(pc: str, os_: str) -> str:
    """Each PC and OS has its own key (the gaming PC's Windows and Omarchy each made theirs)."""
    return os.path.join(SSH_DIR, f"pc_steps_{pc}_{os_}_ed25519")


def host_alias(pc: str, os_: str) -> str:
    """The name its host key is pinned under: one PC can answer at one address in two OSes."""
    return f"pcsteps-{pc}-{os_}"


def targets(step: dict) -> list[str]:
    """The PCs a PC step is asked on: the one it names, else every PC set up for its OS ([""] if none)."""
    if step.get("pc"):
        return [step["pc"]]
    reg = pc_registry()
    return sorted(p for p, oses in reg.items() if pc_os(step["host"]) in oses) or [""]


def pc_ready(pc: str, os_: str) -> bool:
    """Set up on the Pi's side: this PC's key exists and its setup wrote its line (the PC isn't asked)."""
    return bool(pc) and os.path.isfile(pc_key(pc, os_)) and os_ in pc_registry().get(pc, {})


def setup_hint(pc: str, os_: str) -> str:
    name = pc or "gaming"
    if os_ == "linux":
        return f"<code>sudo bash pc/install-pc-steps.sh --name {name}</code> once on Omarchy"
    return f"<code>pc\\install-pc-steps.ps1 -Name {name}</code> once there, as Administrator"


def port_open(host: str, port: int, timeout: float = 2.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def wol_target(pc: str, os_: str) -> tuple[bytes, str] | None:
    """(MAC, broadcast) to wake pc: from its line for os_, else from its other OS's line."""
    oses = pc_registry().get(pc, {})
    for e in (oses.get(os_), *(v for k, v in oses.items() if k != os_)):
        if not e:
            continue
        mac = re.sub(r"[:-]", "", e["mac"])
        if re.fullmatch(r"[0-9A-Fa-f]{12}", mac):
            bcast = e["bcast"] if re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", e["bcast"]) else "255.255.255.255"
            return bytes.fromhex(mac), bcast
    return None


def send_wol(mac: bytes, bcast: str) -> None:
    pkt = b"\xff" * 6 + mac * 16
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for port in (9, 7):
            s.sendto(pkt, (bcast, port))


async def ensure_up(pc: str, os_: str, say) -> str:
    """'' when pc answers on os_'s SSH port, else why not. Wakes the PC if it's off and waits up to
    WAKE_WAIT; `say(text)` is awaited with progress for the card."""
    oses = pc_registry().get(pc, {})
    me = oses.get(os_)
    label = pc_label(pc)
    if not me:
        return f"{label} isn't set up for {OS_NAMES[os_]} steps yet"
    others = [(k, v) for k, v in oses.items() if k != os_]
    loop = asyncio.get_running_loop()
    end = loop.time() + WAKE_WAIT
    woke = 0.0
    while True:
        if await asyncio.to_thread(port_open, me["host"], me["port"]):
            if woke:
                await asyncio.sleep(20)    # let sshd (and WSL) settle after a boot
            return ""
        for k, v in others:
            if await asyncio.to_thread(port_open, v["host"], v["port"]):
                return (f"{label} is running {OS_NAMES[k]}. Switch it to {OS_NAMES[os_]} with /pc, "
                        f"then tap Ask again.")
        if loop.time() >= end:
            return (f"{label} didn't come up in {OS_NAMES[os_]} within {WAKE_WAIT // 60} min. "
                    f"Turn it on, then tap Ask again.")
        if not woke or loop.time() - woke > 180:     # (again every 3 min: a packet can get lost)
            wol = wol_target(pc, os_)
            if not wol:
                return f"{label} is off and I have no Wake-on-LAN address for it. Turn it on, then tap Ask again."
            await asyncio.to_thread(send_wol, *wol)
            if not woke:
                await say(f"💤 {label} was off: I woke it and I'm waiting for {OS_NAMES[os_]}…")
            woke = loop.time()
        await asyncio.sleep(10)


async def ask_pc(pc: str, os_: str, line: str, on_line=None, timeout: float = RUN_LIMIT,
                 data: bytes | None = None) -> list[str]:
    """Send one request to pc's step runner over SSH with its own key; return every answer line.
    data (a Windows step's files) goes on stdin; otherwise stdin is empty."""
    e = pc_registry().get(pc, {}).get(os_)
    key = pc_key(pc, os_) if pc else ""
    if not e or not os.path.isfile(key):
        raise FileNotFoundError(key)
    cmd = [PC_SSH, "-i", key, "-p", str(e["port"]), "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
           "-o", f"UserKnownHostsFile={PC_KNOWN}", "-o", f"HostKeyAlias={host_alias(pc, os_)}",
           "-o", "StrictHostKeyChecking=yes",
           "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=30", f"{e['user']}@{e['host']}", line]
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdin=asyncio.subprocess.PIPE if data else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    if data:
        try:
            proc.stdin.write(data)
            await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass    # the answer below says why
        finally:
            proc.stdin.close()
    out: list[str] = []
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    try:
        while True:
            raw = await asyncio.wait_for(proc.stdout.readline(), timeout=max(1, end - loop.time()))
            if not raw:
                break
            ln = raw.decode("utf-8", "replace").rstrip("\r\n")
            out.append(ln)
            if on_line:
                await on_line(ln)
        err = (await proc.stderr.read()).decode("utf-8", "replace")
        await proc.wait()
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    if not out:
        again = ("pc\\install-pc-steps.ps1 -Name " if os_ == "windows" else "sudo bash pc/install-pc-steps.sh --name ") + pc
        if "Host key verification failed" in err:
            twin = [k for k, v in pc_registry().get(pc, {}).items()
                    if k != os_ and (v["host"], v["port"]) == (e["host"], e["port"])]
            if twin:    # both OSes answer on one address and port: a wrong key may just be the other OS
                out = [f"ERR {pc_label(pc)} may be running {OS_NAMES[twin[0]]}, not {OS_NAMES[os_]}: switch it "
                       f"with /pc and tap Ask again. If it is in {OS_NAMES[os_]}, re-run {again}"]
            else:
                out = [f"ERR {pc_label(pc)}'s SSH host key isn't the one its setup pinned: re-run {again}"]
        elif "Permission denied" in err:
            out = [f"ERR {pc_label(pc)} doesn't accept its steps key: re-run {again}"]
        else:
            out = [f"ERR no answer from {pc_label(pc)} ({err.strip()[-200:] or 'exit ' + str(proc.returncode)})"]
    return out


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
    # On the waiting list before the card is sent: when the message can't go out (Telegram or the
    # line is down) the step is still on /steps until it is done, not lost.
    cat_cache: dict[str, dict] = {}
    for sid, commit in asks:
        cat = cat_cache.setdefault(commit, catalog_at(commit))
        step = runner.step_for(cat, sid) if runner else None
        if not step:
            continue
        for p in (targets(step) if step["host"] in PC_HOSTS else [""]):
            st["pending"].setdefault(step_key(step, p), {"commit": commit, "ts": time.time(), "msg": None})
    save_state(st)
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


def _title(cat: dict, key: str) -> str:
    try:
        sid, pc = split_key(key)
    except ValueError:
        return key
    step = runner.step_for(cat, sid) if runner else None
    title = step["title"] if step else sid
    return f"{title} ({pc_label(pc)})" if pc else title


# ---------------------------------------------------------------------------------------------
# the overview (/steps)
#
# Until 2026-12-25 it listed every card ever asked and not answered, done or not, and then one
# button per catalog row, named by id, in one column of about 30. Now: only what is still to do,
# grouped by machine, each with a number to tap; running a step by hand is one menu per machine.

GROUPS = [("pi", "🍓 Pi"), ("windows", "🪟 Windows"), ("wsl", "🐧 WSL"), ("linux", "🎮 Omarchy"),
          ("yours", "🖐 Yours")]
GROUP_NAMES = dict(GROUPS)
STUCK_AFTER = RUN_LIMIT + 600      # a card still "running" after this never got its result back
PER_ROW = 6                        # number buttons in a row


def group_of(step: dict) -> str:
    """Which machine's list a step is on; settings for .env and by-hand steps are "yours"."""
    return step["host"] if step["host"] in ("pi", *PC_HOSTS) else "yours"


def still_changed(last_commit: str, head_commit: str, step: dict) -> bool:
    """Has what this step installs changed since it last ran? Its script, a file its `when` names,
    or its own row. Narrower than changed_between(), which also counts any other row of the catalog."""
    if not _SHA.match(last_commit or "") or last_commit == head_commit:
        return False
    rc, out = _git("diff", "--name-only", last_commit, head_commit)
    if rc != 0:
        return True                # can't tell: keep asking
    own = set(step_paths(step)) - {CATALOG}
    when = step.get("when") or ""
    try:
        rx = re.compile(when) if when and when != "-" else None
    except re.error:
        rx = None
    files = out.split()
    if any(f in own or (rx and rx.search(f)) for f in files):
        return True
    if CATALOG in files:
        before = runner.step_for(catalog_at(last_commit), step["id"]) if runner else None
        return before != step
    return False


def verdict(st: dict, cat: dict, key: str, head_commit: str, now: float | None = None) -> tuple[str, str]:
    """(todo | done | gone, a few words). done: it ran fine after it was asked, or nothing it
    installs changed since it last ran fine. gone: the catalog no longer has it."""
    now = now or time.time()
    try:
        sid, _pc = split_key(key)
    except ValueError:
        return "gone", ""
    step = runner.step_for(cat, sid) if runner else None
    if not step:
        return "gone", ""
    p = st["pending"].get(key) or {}
    last = st["last"].get(key) or {}
    if last.get("rc") == 0:
        if float(last.get("ts") or 0) >= float(p.get("ts") or 0):
            return "done", "ran fine after it was asked"
        if head_commit and not still_changed(str(last.get("commit") or ""), head_commit, step):
            return "done", "nothing it installs changed since it last ran"
    if p.get("running"):
        if now - float(p.get("started") or p.get("ts") or 0) > STUCK_AFTER:
            return "todo", "started, but no result came back"
        return "todo", "running now"
    if p.get("not_run"):
        return "todo", "didn't run last time"
    if last and last.get("rc") not in (0, None):
        return "todo", "failed last time"
    if "msg" in p and not p.get("msg"):
        return "todo", "its message couldn't be sent, so you were not told"
    return "todo", ""


def tidy(st: dict, cat: dict, head_commit: str) -> list[str]:
    """Take what is done or gone off the waiting list. Returns the titles removed."""
    removed = []
    for key in list(st["pending"]):
        what, _ = verdict(st, cat, key, head_commit)
        if what != "todo":
            removed.append(_title(cat, key))
            st["pending"].pop(key, None)
    return removed


def _ago(ts: float, now: float | None = None) -> str:
    days = int(((now or time.time()) - ts) // 86400)
    return "today" if days <= 0 else ("yesterday" if days == 1 else f"{days} days ago")


def _fit(lines: list[str], limit: int = 3900) -> str:
    """The lines as one message Telegram accepts: whole lines only, never cut inside a tag."""
    out, size = [], 0
    for ln in lines:
        if size + len(ln) + 1 > limit:
            out.append("<i>… cut, too long for one message</i>")
            break
        out.append(ln)
        size += len(ln) + 1
    return "\n".join(out)


def _number_rows(keys: list[str]) -> list[list[tuple[str, str]]]:
    btns = [(str(i), f"rs:ask:{k}") for i, k in enumerate(keys, 1)]
    return [btns[i:i + PER_ROW] for i in range(0, len(btns), PER_ROW)]


def _hand_keys(st: dict, cat: dict) -> dict[str, list[tuple[str, dict]]]:
    """{group: [(card key, step)]} of everything that can be opened by hand, in catalog order."""
    out: dict[str, list[tuple[str, dict]]] = {g: [] for g, _ in GROUPS}
    for step in cat.values():
        if step["host"] in PC_HOSTS:
            for pc in targets(step):
                out[group_of(step)].append((step_key(step, pc), step))
        else:
            out[group_of(step)].append((step["id"], step))
    return out


async def _list_screen(note: str = ""):
    e = html.escape
    st = load_state()
    h = await asyncio.to_thread(head)
    cat = await asyncio.to_thread(catalog_at, h) if h else {}
    ready = await runner_ready()
    lines = ["🔐 <b>Root steps</b>",
             "🍓 Pi: " + ("✅ ready" if ready else
                         "❌ not installed yet: run <code>sudo bash scripts/install-pi-steps.sh</code> once")]
    reg = pc_registry()
    for pc in sorted(set(reg) | {"gaming", "pad"}):
        oses = ("windows", "linux") if pc in reg and "linux" in reg[pc] or pc == "gaming" else ("windows",)
        bits = [f"{OS_NAMES[o]} " + ("✅" if pc_ready(pc, o) else "❌ not set up") for o in oses]
        lines.append(f"💻 {e(pc_label(pc))}: " + " · ".join(bits))
    removed = await asyncio.to_thread(tidy, st, cat, h) if cat else []
    if removed:
        save_state(st)
        lines += ["", f"🧹 <i>Taken off the list, no longer needed: {e('; '.join(removed))}</i>"]
    if note:
        lines += ["", note]
    waiting: list[str] = []
    by_group: dict[str, list[str]] = {}
    for key in st["pending"]:
        try:
            step = runner.step_for(cat, split_key(key)[0]) if runner else None
        except ValueError:
            step = None
        # no step: the list couldn't be read just now (tidy() didn't run): still shown, under Yours
        by_group.setdefault(group_of(step) if step else "yours", []).append(key)
    if by_group:
        lines += ["", f"<b>Waiting for you</b> ({sum(len(v) for v in by_group.values())})"]
        for g, name in GROUPS:
            if by_group.get(g):
                lines.append(name)
            for key in by_group.get(g, []):
                waiting.append(key)
                _, why = verdict(st, cat, key, h)
                asked = _ago(float(st["pending"][key].get("ts") or 0))
                lines.append(f"  <b>{len(waiting)}.</b> {e(_title(cat, key))}\n      <i>asked {asked}"
                             + (f" · {e(why)}" if why else "") + "</i>")
        lines += ["", "<i>Tap a number for its card: ▶️ Run it there, or Not now to drop it from this list.</i>"]
    else:
        lines += ["", "✅ <b>Nothing is waiting for you.</b>"]
    rows = _number_rows(waiting)
    hand = _hand_keys(st, cat)
    menu = [(f"{name} ({len(hand[g])})", f"rs:menu:{g}") for g, name in GROUPS if hand[g]]
    if menu:
        lines += ["", "<b>Run any step by hand</b>: pick a machine"]
        rows += [menu[i:i + 3] for i in range(0, len(menu), 3)]
    rows.append([("🔄 Refresh", "rs:list")])
    return _fit(lines), rows


async def _menu_screen(group: str):
    """One machine's steps: a numbered list with when each last ran, a number to tap for its card."""
    e = html.escape
    st = load_state()
    h = await asyncio.to_thread(head)
    cat = await asyncio.to_thread(catalog_at, h) if h else {}
    items = _hand_keys(st, cat).get(group, [])
    lines = [f"🔐 <b>Root steps</b> · {GROUP_NAMES.get(group, group)}", ""]
    if group in PC_HOSTS:          # how to set a PC up is said here, not on the overview
        os_ = pc_os(group)
        reg = pc_registry()
        for pc in sorted(set(reg) | {"gaming", "pad"}):
            if os_ == "linux" and not (pc == "gaming" or "linux" in reg.get(pc, {})):
                continue
            if not pc_ready(pc, os_):
                lines.append(f"❌ {e(pc_label(pc))} isn't set up for steps: {setup_hint(pc, os_)}")
        if lines[-1] != "":
            lines.append("")
    keys = []
    for key, step in items:
        keys.append(key)
        _sid, pc = split_key(key)
        last = st["last"].get(key)
        if step["host"] == "env":
            state = "a setting for .env"
        elif step["host"] == "manual":
            state = "yours to run"
        elif not last:
            state = "never run from here"
        else:
            state = ("✅ " if last.get("rc") == 0 else "❌ ") + time.strftime("%-d %b", time.localtime(last.get("ts", 0)))
        where = f" ({e(pc_label(pc))})" if pc else ""
        lines.append(f"<b>{len(keys)}.</b> {e(step['title'][:110])}{where}\n      <i>{state}</i>")
    if not keys:
        lines.append("Nothing here.")
    else:
        lines += ["", "<i>Tap a number: you get its card first, nothing runs until you tap ▶️ Run on it.</i>"]
    rows = _number_rows(keys) + [[("⬅️ Back", "rs:list")]]
    return _fit(lines), rows


async def on_callback(update, context) -> None:
    q = update.callback_query
    if not _is_owner(update):
        await q.answer()
        return
    parts = (q.data or "").split(":")
    action, key = (parts + ["", ""])[1:3]
    if action == "list":
        await q.answer()
        text, rows = await _list_screen()
        await _edit(q, text, rows)
        return
    if action == "menu":
        await q.answer()
        if key in GROUP_NAMES:
            text, rows = await _menu_screen(key)
            await _edit(q, text, rows)
        return
    try:
        sid, pc = split_key(key)
    except ValueError:
        await q.answer()
        return
    st = load_state()
    if action == "ask":
        await q.answer()
        h = await asyncio.to_thread(head)
        if h:
            await _send_card(context.bot, st, sid, h, pc=pc or None)   # "<id>@": no PC was set up then
            save_state(st)
        return
    if action in ("no", "ok"):
        st["pending"].pop(key, None)
        save_state(st)
        await q.answer("OK")
        await _edit(q, q.message.text_html + ("\n\n<i>Done, thanks.</i>" if action == "ok" else "\n\n<i>Not now: /steps has it.</i>"))
        return
    if action == "run":
        await _run(q, context, st, key)


async def _edit(q, text: str, rows=None) -> None:
    try:
        await q.edit_message_text(text[:4000], parse_mode="HTML", reply_markup=_markup(rows))
    except Exception as e:  # noqa: BLE001  (not modified, too old…)
        print(f"[rootsteps] edit: {e}")


async def _run(q, context, st: dict, key: str) -> None:
    sid, pc = split_key(key)
    p = st["pending"].get(key)
    if not p or (p.get("running") and time.time() - p.get("started", 0) < RUN_LIMIT + WAKE_WAIT):
        await q.answer("Already running or no longer asked: see /steps", show_alert=True)
        return
    h = await asyncio.to_thread(head)
    commit = p["commit"]
    cat = await asyncio.to_thread(catalog_at, h) if h else {}
    step = runner.step_for(cat, sid) if runner else None
    is_pc = bool(step) and step["host"] in PC_HOSTS
    if h and is_pc and pc is None:
        # a card from before each PC got its own card: ask again, one card per PC
        st["pending"].pop(key, None)
        await q.answer()
        await _edit(q, q.message.text_html + "\n\n<i>Asked again below, once for each PC.</i>")
        await _send_card(context.bot, st, sid, h)
        save_state(st)
        return
    if (not h or not step or not (step["host"] == "pi" or is_pc) or (pc is not None) != is_pc
            or (is_pc and step.get("pc") and step["pc"] != pc)):
        st["pending"].pop(key, None)
        save_state(st)
        await q.answer()
        await _edit(q, q.message.text_html + "\n\n<i>This step is no longer in the list on main.</i>")
        return
    pc = pc or ""
    if h != commit and await asyncio.to_thread(changed_between, commit, h, step):
        # main moved on and this step changed: ask again, don't run what you didn't see
        p["commit"] = h
        save_state(st)
        await q.answer("It changed: check it again", show_alert=True)
        text, rows = card(st, step, h, "⚠️ main moved on and this step changed since you were asked. Tap Run again to run it as it is now.", pc)
        await _edit(q, text, rows)
        return
    p["commit"] = commit = h
    p["running"], p["started"] = True, time.time()
    save_state(st)
    await q.answer("Running…")
    base, _ = card(st, step, commit, "", pc)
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

    os_ = pc_os(step["host"]) if is_pc else ""
    try:
        why = ""
        if is_pc and not pc_ready(pc, os_):
            raise FileNotFoundError(pc)    # not set up: don't wake the PC for nothing
        data = None
        if is_pc and step["host"] == "windows":
            try:
                data = await asyncio.to_thread(windows_bundle, commit, step)
            except Exception as e:  # noqa: BLE001
                why = f"couldn't read its files at {commit[:7]} on the Pi: {e}"
        if is_pc and not why:
            async def woke(text: str) -> None:
                await _edit(q, base + f"\n\n{html.escape(text)}")
            why = await ensure_up(pc, os_, woke)
        if why:
            ok, result = False, f"❌ Not run: {html.escape(why)}"
        else:
            line = f"run {sid} {commit}"
            if is_pc:
                lines = await ask_pc(pc, os_, line, on_line=progress, data=data)
            else:
                lines = await ask_runner(line, on_line=progress)
            ok, result = summarize(lines, step["host"])
    except (FileNotFoundError, ConnectionRefusedError):
        ok, result = False, ((f"❌ Not run: {html.escape(pc_label(pc))} isn't set up for "
                              f"{OS_NAMES[os_]} steps yet. Run {setup_hint(pc, os_)}, then tap /steps.") if is_pc else
                             ("❌ Not run: the runner isn't installed on the Pi yet. Run "
                              "<code>sudo bash scripts/install-pi-steps.sh</code> once, then tap /steps."))
        lines = []
    except Exception as e:  # noqa: BLE001
        ok, result = summarize(lines, step["host"])
        result += f"\n({html.escape(type(e).__name__)})"
    st = load_state()
    ran = bool(lines) and any(ln.startswith("RESULT ") for ln in lines)
    if ok:
        st["pending"].pop(key, None)
    elif key in st["pending"]:
        # failed or didn't run: still waiting for you, with a few words on the /steps overview
        # (it used to drop off, so the overview said "Nothing is waiting for you")
        left = st["pending"][key]
        left.pop("running", None)
        left.pop("started", None)
        left["not_run"] = not ran
    if ran:
        rc = next(ln for ln in reversed(lines) if ln.startswith("RESULT ")).split()[1]
        st["last"][key] = {"commit": commit, "ts": time.time(), "rc": int(rc) if rc.lstrip("-").isdigit() else -1}
    save_state(st)
    await _edit(q, base + "\n\n" + result, None if ok else [[("🔁 Ask again", f"rs:ask:{key}")]])


def register(app) -> None:
    from telegram.ext import CallbackQueryHandler, CommandHandler
    app.add_handler(CommandHandler("steps", steps_cmd))
    app.add_handler(CallbackQueryHandler(on_callback, pattern=r"^rs:"))
    if ENABLED and app.job_queue:
        app.job_queue.run_repeating(deploy_job, interval=60, first=45, name="root_steps")
    print(f"✅ /steps registered  (asks after deploys {'on' if ENABLED else 'off'})")
