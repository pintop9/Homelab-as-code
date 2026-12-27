"""
keys_view.py — every API key, token, password and SSH key, tracked without showing them  (/keys)
=================================================================
The list of keys is keys_inventory.json (in git: names and places only, never a
value). /keys checks each one on this machine and shows:

  • set / missing, and whether its file is readable by other users (chmod 600)
  • a fingerprint: HMAC-SHA256 of the value with a random salt that never leaves
    this machine (keys_state.json, git-ignored), first 8 hex characters. It tells
    you when a key changed, and can't be turned back into the key or checked
    against a guess anywhere else.
  • since when it has had this value (first seen with this fingerprint), and
    "rotate due" once that is older than the inventory's rotate_days
  • expiry dates you set: /keys expire <id> 2027-03-01  (·  /keys expire <id> off), and the
    ones keys_alert.py reads by itself (GitHub tokens tell GitHub's API their expiry date); a key
    that stopped working at its service (keys_alert.py's daily sign-in check) shows 🔴
  • SSH keys: type, SHA256 fingerprint and comment (what ssh-keygen -l prints:
    public information), key file permissions, and who can log in to this
    machine (~/.ssh/authorized_keys, fingerprints only)
  • ❓ keys found here that aren't in the inventory (a *_KEY / *_TOKEN / *_PASS…
    line in a known env file, or a private key in ~/.ssh), so nothing slips by
  • GitHub Actions secrets: names and last update, when GITHUB_TOKEN may read them
  • Kubernetes secrets (PC): created date, keys and fingerprint, when kubectl
    works here (run it on the PC: python3 scripts/gsbot/keys_view.py --host pc)

No value is ever printed, logged or sent anywhere: not the key, not part of it,
not its length.

/keys                 overview, grouped by machine
/keys <id>            one key: where it is, what uses it, how to get a new one
/keys expire <id> <YYYY-MM-DD|off>
/keys check           expiry dates and keys that stopped working, checked now (keys_alert.py)
CLI: python3 keys_view.py [--host pi|pc] [--github]   (plain text, for Hermes / a terminal)

Settings: KEYS_HOST (default pi: which inventory host this machine is),
GITHUB_TOKEN + GSBOT_GITHUB_REPO (GitHub secrets list). Callback prefix "ky:".
"""
from __future__ import annotations

import argparse
import base64
import glob
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import threading
import time
import urllib.error
import urllib.request
from datetime import date, datetime

try:
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
    from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes
except ImportError:          # the CLI on a machine without the bot's venv
    InlineKeyboardButton = InlineKeyboardMarkup = Update = ContextTypes = None  # type: ignore

BOT_DIR = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(BOT_DIR))
INVENTORY = os.path.join(BOT_DIR, "keys_inventory.json")
LOCAL = os.path.join(BOT_DIR, "keys_local.json")        # your expiry dates (git-ignored)
STATE = os.path.join(BOT_DIR, "keys_state.json")        # salt + fingerprints seen (git-ignored)
AUTO = os.path.join(BOT_DIR, "keys_alert_state.json")   # keys_alert.py: expiry dates read, failed sign-ins (git-ignored)
OWNER_ID = int((os.environ.get("TELEGRAM_ALLOWED_USER_ID") or "0").strip() or "0")
HOST = (os.environ.get("KEYS_HOST") or "pi").strip().lower()
GITHUB_REPO = (os.environ.get("GSBOT_GITHUB_REPO") or "your-github-user/homelab-as-code").strip()
EXPIRY_WARN_DAYS = 14
SECRET_NAME = re.compile(r"(API_KEY|TOKEN|PASS|PASSWORD|SECRET|PRIVATE_KEY)$")
HOST_TITLES = {"pi": "🍓 Pi", "pc": "💻 PC (Hermes)", "github": "🐙 GitHub Actions", "dev": "🧑‍💻 Dev machine"}
_LOCK = threading.Lock()


# =============================================================
# files
# =============================================================
def _read_json(path: str, default):
    try:
        with open(path, encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, type(default)) else default
    except (OSError, ValueError):
        return default


def _write_json(path: str, data) -> None:
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)   # never readable by others, not even briefly
    os.fchmod(fd, 0o600)                                              # an older .tmp may have kept wider rights
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1)
    os.replace(tmp, path)                                             # same inode: keeps 0600


def inventory() -> list[dict]:
    return [k for k in _read_json(INVENTORY, {}).get("keys", []) if isinstance(k, dict) and k.get("id")]


def _path(p: str) -> str:
    p = os.path.expanduser(p)
    return p if os.path.isabs(p) else os.path.join(REPO, p)


def parse_env_file(path: str) -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip().removeprefix("export ").strip()
                v = v.strip()
                if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
                    v = v[1:-1]
                out[k] = v
    except OSError:
        pass
    return out


def _loose_perms(path: str) -> bool:
    try:
        return bool(os.stat(path).st_mode & (stat.S_IRWXG | stat.S_IRWXO))
    except OSError:
        return False


def _mtime(path: str) -> float | None:
    try:
        return os.path.getmtime(path)
    except OSError:
        return None


# =============================================================
# fingerprints (salted, never reversible, never comparable elsewhere)
# =============================================================
def _state() -> dict:
    st = _read_json(STATE, {})
    if not st.get("salt"):
        st["salt"] = secrets.token_hex(32)
        st.setdefault("seen", {})
        try:
            _write_json(STATE, st)
        except OSError as e:
            print(f"[keys] can't save state: {e}")
    st.setdefault("seen", {})
    return st


def fingerprint(value: str | bytes, salt: str) -> str:
    raw = value.encode() if isinstance(value, str) else value
    return hmac.new(bytes.fromhex(salt), raw, hashlib.sha256).hexdigest()[:8]


def _track(st: dict, key_id: str, fp: str, now: float) -> dict:
    """Remember when this key got its current value. Returns {since, changed (previous change time)}."""
    seen = st["seen"].setdefault(key_id, {})
    if seen.get("fp") != fp:
        if seen.get("fp"):
            seen["prev_since"] = seen.get("since")
            seen["changed"] = now
        seen["fp"], seen["since"] = fp, now
        st["_dirty"] = True
    return seen


# =============================================================
# checking one key
# =============================================================
def ssh_info(path: str) -> dict:
    """ssh-keygen -l on the .pub (or the private key): {bits, fp, comment, type} or {error}."""
    target = path + ".pub" if os.path.exists(path + ".pub") else path
    if not shutil.which("ssh-keygen"):
        return {"error": "ssh-keygen not installed"}
    try:
        out = subprocess.run(["ssh-keygen", "-l", "-f", target], capture_output=True, text=True,
                             timeout=10, stdin=subprocess.DEVNULL).stdout.strip()
    except (OSError, subprocess.SubprocessError) as e:
        return {"error": str(e)}
    return parse_ssh_fp(out.splitlines()[0] if out else "")


def parse_ssh_fp(line: str) -> dict:
    m = re.match(r"(\d+)\s+(\S+)\s+(.*?)\s*\((\w+)\)\s*$", line or "")
    if not m:
        return {"error": "can't read the key (passphrase or format)"}
    return {"bits": int(m.group(1)), "fp": m.group(2), "comment": m.group(3).strip(), "type": m.group(4)}


def _days(ts: float | None, now: float) -> int | None:
    return None if not ts else int((now - ts) // 86400)


def env_value(entry: dict) -> str:
    """The value of an env key on this machine ("" when not here). For checks in memory only:
    never print, log or store it."""
    env = (entry.get("where") or {}).get("env") or {}
    f, var = env.get("file", ""), env.get("var", "")
    if not var:
        return ""
    value = ""
    if f == "scripts/gsbot/.env" and os.environ.get(var):
        value = os.environ[var].strip()
    return value or parse_env_file(_path(f)).get(var, "").strip()


def check(entry: dict, st: dict, local: dict, now: float | None = None, host: str = HOST,
          auto: dict | None = None) -> dict:
    """{level: ok|warn|bad|off|away, facts: [str], since, fp, expires, expires_src, fails}.
    Never contains a value. auto = keys_alert.py's findings per id ({expires, fails, fp})."""
    now = now or time.time()
    where = entry.get("where") or {}
    res: dict = {"level": "ok", "facts": []}
    facts = res["facts"]

    def worse(level: str) -> None:
        order = ["away", "off", "ok", "warn", "bad"]
        if order.index(level) > order.index(res["level"]):
            res["level"] = level

    if "env" in where:
        f = where["env"].get("file", "")
        path = _path(f)
        value = env_value(entry)
        if not value:
            if entry.get("host") != host and not os.path.exists(path):
                res["level"] = "away"
                facts.append(f"lives on {entry.get('host')}")
            elif entry.get("optional"):
                res["level"] = "off"
                facts.append("not set (optional)")
            else:
                res["level"] = "bad"
                facts.append("missing" if os.path.exists(path) else f"{f} missing")
        else:
            fp = fingerprint(value, st["salt"])
            seen = _track(st, entry["id"], fp, now)
            res["fp"], res["since"] = fp, seen.get("since")
            facts.append(f"set · fp {fp}")
            if seen.get("changed"):
                res["changed"] = seen["changed"]
            if os.path.exists(path) and _loose_perms(path):
                worse("warn")
                facts.append(f"{f} readable by others: chmod 600")
    elif "ssh" in where and (os.path.exists(_path(where["ssh"])) or entry.get("host") == host):
        path = _path(where["ssh"])
        if not os.path.exists(path):
            res["level"] = "off" if entry.get("optional") else "bad"
            facts.append("not set up here" if entry.get("optional") else "key file missing")
        else:
            info = ssh_info(path)
            if info.get("error"):
                worse("warn")
                facts.append(info["error"])
            else:
                res["fp"] = info["fp"]
                facts.append(f"{info['type']} {info['bits']} · {info['fp']}")
                seen = _track(st, entry["id"], info["fp"], now)
                res["since"] = seen.get("since")
                if seen.get("changed"):
                    res["changed"] = seen["changed"]
            res["mtime"] = _mtime(path)
            if _loose_perms(path):
                worse("bad")
                facts.append("private key readable by others: chmod 600")
    elif "file" in where and (os.path.exists(_path(where["file"])) or entry.get("host") == host):
        path = _path(where["file"])
        if not os.path.exists(path):
            res["level"] = "off" if entry.get("optional") else "bad"
            facts.append("not here" + (" (optional)" if entry.get("optional") else ""))
        else:
            res["mtime"] = _mtime(path)
            facts.append(f"file updated {_fmt_day(res['mtime'])}")
            if _loose_perms(path):
                worse("warn")
                facts.append("readable by others: chmod 600")
    elif "k8s" in where and shutil.which("kubectl"):
        k = k8s_info(where["k8s"], st["salt"])
        if k.get("error"):
            res["level"] = "off" if entry.get("optional") else "warn"
            facts.append(k["error"])
        else:
            res["fp"] = k.get("fp")
            facts.append(f"created {_fmt_day(k['created'])}" + (f" · fp {k['fp']}" if k.get("fp") else ""))
            res["since"] = k["created"]
            if k.get("fp"):
                _track(st, entry["id"], k["fp"], now)
    elif "gh_secret" in where:
        res["level"] = "away"
        facts.append("GitHub secret (🐙 button / --github for its date)")
    else:
        res["level"] = "away"
        facts.append(f"lives on {entry.get('host')}")

    # age, rotation, expiry
    if res["level"] in ("ok", "warn"):
        since = res.get("since") or res.get("mtime")
        age = _days(since, now)
        rot = entry.get("rotate_days")
        if age is not None:
            facts.append(f"since {_fmt_day(since)} ({age}d)" if res.get("since") else f"file {age}d old")
            if rot and age > rot:
                worse("warn")
                facts.append(f"rotate due (every {rot}d)")
    mine = local.get(entry["id"]) or {}
    found = (auto or {}).get(entry["id"]) or {}
    if found and found.get("fp") and res.get("fp") and found["fp"] != res["fp"]:
        found = {}                      # read for the key before this one: the next check reads it again
    if found and found.get("fp") and not res.get("fp"):
        found = {}                      # read for a key that isn't set here any more
    exp, src = mine.get("expires"), "you"
    if exp and mine.get("fp") and res.get("fp") and mine["fp"] != res["fp"]:
        facts.append("key changed since you set its expiry date")
        exp = None                      # the date was for the old key
    if not exp and found.get("expires"):
        exp, src = found["expires"], found.get("source") or "its service"
    if exp:
        try:
            left = (date.fromisoformat(exp) - datetime.fromtimestamp(now).date()).days
            res["expires"], res["expires_src"] = exp, src
            tag = "" if src == "you" else f" (from {src})"
            if left < 0:
                worse("bad")
                facts.append(f"EXPIRED {exp}{tag}")
            elif left <= EXPIRY_WARN_DAYS:
                worse("warn")
                facts.append(f"expires {exp} ({left}d){tag}")
            else:
                facts.append(f"expires {exp}{tag}")
        except ValueError:
            pass
    if found.get("fails"):
        res["fails"] = found["fails"]
        worse("bad")
        facts.append(f"stopped working: {found['fails']}")
    return res


def k8s_info(ref: str, salt: str) -> dict:
    """ref = namespace/secret:key → {created (ts), keys, fp}. The value is hashed in memory only."""
    m = re.match(r"([^/]+)/([^:]+)(?::(.+))?$", ref or "")
    if not m:
        return {"error": f"bad k8s ref {ref}"}
    ns, name, key = m.groups()
    try:
        p = subprocess.run(["kubectl", "-n", ns, "get", "secret", name, "-o", "json"],
                           capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as e:
        return {"error": f"kubectl: {e}"}
    if p.returncode != 0:
        return {"error": "Secret not found" if "NotFound" in p.stderr else "kubectl failed"}
    try:
        d = json.loads(p.stdout)
        created = datetime.fromisoformat(d["metadata"]["creationTimestamp"].replace("Z", "+00:00")).timestamp()
        data = d.get("data") or {}
        out = {"created": created, "keys": sorted(data)}
        if key and key in data:
            out["fp"] = fingerprint(base64.b64decode(data[key]), salt)
        return out
    except (ValueError, KeyError, TypeError):
        return {"error": "can't read kubectl output"}


def github_secrets() -> dict:
    """GET /repos/{repo}/actions/secrets: names + updated_at only (GitHub never returns values)."""
    tok = (os.environ.get("GITHUB_TOKEN") or "").strip()
    if not tok:
        return {"error": "GITHUB_TOKEN not set"}
    req = urllib.request.Request(f"https://api.github.com/repos/{GITHUB_REPO}/actions/secrets?per_page=100",
                                 headers={"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json",
                                          "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "gsbot"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            d = json.load(r)
        return {s["name"]: s.get("updated_at") or s.get("created_at") for s in d.get("secrets", [])}
    except urllib.error.HTTPError as e:
        if e.code in (401, 403, 404):
            return {"error": "GITHUB_TOKEN can't list secrets (fine-grained token needs Secrets: Read)"}
        return {"error": f"GitHub HTTP {e.code}"}
    except Exception as e:  # noqa: BLE001
        return {"error": f"GitHub: {type(e).__name__}"}


# =============================================================
# things here that the inventory doesn't know about
# =============================================================
def unlisted(items: list[dict]) -> list[str]:
    known_vars = {(e["where"]["env"]["file"], e["where"]["env"]["var"]) for e in items if "env" in e.get("where", {})}
    files = sorted({f for f, _ in known_vars})
    out = []
    for f in files:
        for var, val in parse_env_file(_path(f)).items():
            if val and SECRET_NAME.search(var) and (f, var) not in known_vars:
                out.append(f"{var} in {f}")
    known_ssh = {os.path.realpath(_path(e["where"]["ssh"])) for e in items if "ssh" in e.get("where", {})}
    for p in sorted(glob.glob(os.path.expanduser("~/.ssh/*"))):
        if p.endswith(".pub") or not os.path.isfile(p) or os.path.realpath(p) in known_ssh:
            continue
        try:
            with open(p, encoding="utf-8", errors="replace") as fh:
                head = fh.read(64)
        except OSError:
            continue
        if "PRIVATE KEY" in head:
            out.append(f"SSH key ~/.ssh/{os.path.basename(p)}")
    return out


def authorized_keys() -> list[dict]:
    """Who can log in here: one {type, fp, comment} per line of ~/.ssh/authorized_keys."""
    path = os.path.expanduser("~/.ssh/authorized_keys")
    if not os.path.exists(path) or not shutil.which("ssh-keygen"):
        return []
    try:
        out = subprocess.run(["ssh-keygen", "-l", "-f", path], capture_output=True, text=True,
                             timeout=10, stdin=subprocess.DEVNULL).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return [i for i in (parse_ssh_fp(line) for line in out.splitlines()) if not i.get("error")]


# =============================================================
# text
# =============================================================
ICONS = {"ok": "🟢", "warn": "🟡", "bad": "🔴", "off": "⚪", "away": "📍"}


def _fmt_day(ts: float | None) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d") if ts else "?"


def _run_checks(host: str = HOST) -> tuple[list[tuple[dict, dict]], dict]:
    with _LOCK:
        st, local, auto = _state(), _read_json(LOCAL, {}), _read_json(AUTO, {}).get("auto", {})
        now = time.time()
        rows = [(e, check(e, st, local, now, host, auto)) for e in inventory()]
        if st.pop("_dirty", False):
            try:
                _write_json(STATE, st)
            except OSError as e:
                print(f"[keys] can't save state: {e}")
    return rows, local


def overview(host: str = HOST, gh: dict | None = None) -> str:
    rows, _ = _run_checks(host)
    counts = {lvl: sum(1 for _, r in rows if r["level"] == lvl) for lvl in ICONS}
    head = (f"🔑 <b>Keys</b>  🟢 {counts['ok']} · 🟡 {counts['warn']} · 🔴 {counts['bad']} · "
            f"⚪ {counts['off']} unused · 📍 {counts['away']} elsewhere")
    lines = [head, "<i>No values shown: fp = salted fingerprint, changes when the key changes.</i>"]
    for h in ["pi", "pc", "github", "dev"]:
        group = [(e, r) for e, r in rows if e.get("host") == h]
        if not group:
            continue
        lines.append(f"\n<b>{HOST_TITLES.get(h, h)}</b>")
        for e, r in group:
            facts = list(r["facts"])
            if gh and "gh_secret" in e.get("where", {}) and "error" not in gh:
                upd = gh.get(e["where"]["gh_secret"])
                facts = [f"updated {upd[:10]}" if upd else "not set in the repo"]
                r["level"] = "ok" if upd else ("off" if e.get("optional") else "bad")
                if upd and e.get("rotate_days"):
                    age = (date.today() - date.fromisoformat(upd[:10])).days
                    if age > e["rotate_days"]:
                        r["level"] = "warn"
                        facts.append(f"rotate due ({age}d)")
            lines.append(f"{ICONS[r['level']]} {html.escape(e['name'])} <code>{e['id']}</code>: "
                         + html.escape(" · ".join(facts)))
    if gh and gh.get("error"):
        lines.append(f"\n🐙 {html.escape(gh['error'])}")
    extra = unlisted(inventory())
    if extra:
        lines.append("\n❓ <b>Not in the inventory</b> (add to keys_inventory.json)")
        lines += [f"• {html.escape(x)}" for x in extra[:12]]
    who = authorized_keys()
    if who:
        lines.append(f"\n🚪 <b>Can SSH into this {html.escape(HOST_TITLES.get(host, host))}</b>")
        lines += [f"• {html.escape(k['type'])} <code>{html.escape(k['fp'])}</code> {html.escape(k['comment'][:40])}"
                  for k in who[:12]]
    lines.append("\n<i>/keys &lt;id&gt; for details · /keys expire &lt;id&gt; YYYY-MM-DD · /keys check · /apilogs</i>")
    return "\n".join(lines)


def detail(key_id: str, host: str = HOST) -> str:
    rows, local = _run_checks(host)
    match = [(e, r) for e, r in rows if e["id"] == key_id.strip().lower()]
    if not match:
        ids = ", ".join(e["id"] for e, _ in rows)
        return f"No key <code>{html.escape(key_id)}</code>. Ids: {html.escape(ids)}"
    e, r = match[0]
    where = e.get("where") or {}
    places = []
    for k, v in where.items():
        if k == "env":
            places.append(f"{v.get('var')} in {v.get('file')}")
        elif k in ("k8s", "k8s_copy"):
            places.append(f"k8s Secret {v}")
        elif k == "gh_secret":
            places.append(f"GitHub Actions secret {v}")
        else:
            places.append(str(v))
    st = _read_json(STATE, {}).get("seen", {}).get(e["id"], {})
    lines = [f"🔑 <b>{html.escape(e['name'])}</b> <code>{e['id']}</code>",
             f"{ICONS[r['level']]} " + html.escape(" · ".join(r["facts"])),
             f"📦 kind: {html.escape(e.get('kind', '?'))} · machine: {html.escape(HOST_TITLES.get(e.get('host'), e.get('host', '?')))}",
             f"📍 where: " + html.escape("; ".join(places)),
             f"🧩 used by: {html.escape(e.get('used_by', '?'))}",
             f"♻️ new one: {html.escape(e.get('get_new', '?'))}",
             f"⏱ rotate: " + (f"every {e['rotate_days']} days" if e.get("rotate_days") else "only if leaked")]
    if st.get("changed"):
        lines.append(f"🔁 last changed {_fmt_day(st['changed'])} (previous value since {_fmt_day(st.get('prev_since'))})")
    if r.get("expires"):
        src = "" if r.get("expires_src") == "you" else f" (from {r.get('expires_src')})"
        lines.append(f"📅 expires: {r['expires']}{html.escape(src)}")
    else:
        lines.append(f"📅 no expiry set (/keys expire {e['id']} YYYY-MM-DD)")
    if e.get("probe"):
        lines.append(f"🔔 checked once a day at {html.escape(e['probe'])} (keys_alert.py)")
    return "\n".join(lines)


def set_expiry(key_id: str, when: str) -> str:
    ids = {e["id"] for e in inventory()}
    key_id = key_id.strip().lower()
    if key_id not in ids:
        return f"No key <code>{html.escape(key_id)}</code>."
    fp = next((r.get("fp") for e, r in _run_checks()[0] if e["id"] == key_id), None)
    with _LOCK:
        local = _read_json(LOCAL, {})
        if when.strip().lower() in ("off", "none", "-", "clear"):
            local.get(key_id, {}).pop("expires", None)
            local.get(key_id, {}).pop("fp", None)
            msg = f"📅 Expiry cleared for <code>{key_id}</code>."
        else:
            try:
                d = date.fromisoformat(when.strip())
            except ValueError:
                return "Date as YYYY-MM-DD, e.g. <code>/keys expire github_issues 2027-03-01</code>"
            local.setdefault(key_id, {})["expires"] = d.isoformat()
            if fp:
                local[key_id]["fp"] = fp      # a new key later = this date no longer applies
            else:
                local[key_id].pop("fp", None)
            msg = (f"📅 <code>{key_id}</code> expires {d.isoformat()}: I'll show 🟡 {EXPIRY_WARN_DAYS} days before"
                   " and send a message before it runs out (🎛 Key expiry alerts).")
        _write_json(LOCAL, local)
    return msg


def plain(text: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", text))


# =============================================================
# Telegram
# =============================================================
def keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🐙 GitHub secrets", callback_data="ky:gh"),
         InlineKeyboardButton("🔄 Refresh", callback_data="ky:ov")],
        [InlineKeyboardButton("🔔 Expiry check", callback_data="ky:al"),
         InlineKeyboardButton("📒 API logs", callback_data="ak:sum")],
    ])


def _owner(update) -> bool:
    u = update.effective_user
    return bool(OWNER_ID) and u is not None and u.id == OWNER_ID


async def keys_cmd(update, context) -> None:
    import asyncio
    if not _owner(update):
        await update.message.reply_text("🔒 /keys is owner-only.")
        return
    args = list(context.args or [])
    if args and args[0].lower() == "check":
        import keys_alert
        text = await asyncio.to_thread(keys_alert.status_text)
        await update.message.reply_text(text[:4000], parse_mode="HTML", reply_markup=keyboard(),
                                        disable_web_page_preview=True)
        return
    if args and args[0].lower() == "expire":
        text = set_expiry(args[1], args[2]) if len(args) >= 3 else \
            "Usage: <code>/keys expire &lt;id&gt; YYYY-MM-DD</code> (or <code>off</code>)"
        await update.message.reply_text(text, parse_mode="HTML")
        return
    if args:
        text = await asyncio.to_thread(detail, args[0])
        await update.message.reply_text(text[:4000], parse_mode="HTML", disable_web_page_preview=True)
        return
    text = await asyncio.to_thread(overview)
    await update.message.reply_text(text[:4000], parse_mode="HTML", reply_markup=keyboard(),
                                    disable_web_page_preview=True)


async def on_button(update, context) -> None:
    import asyncio
    q = update.callback_query
    if not _owner(update):
        await q.answer("Owner only", show_alert=True)
        return
    await q.answer()
    if q.data == "ky:al":
        import keys_alert
        text = await asyncio.to_thread(keys_alert.status_text)
    else:
        gh = await asyncio.to_thread(github_secrets) if q.data == "ky:gh" else None
        text = await asyncio.to_thread(overview, HOST, gh)
    try:
        await q.edit_message_text(text[:4000], parse_mode="HTML", reply_markup=keyboard(),
                                  disable_web_page_preview=True)
    except Exception:  # noqa: BLE001 — "message is not modified"
        pass


def register(app) -> None:
    app.add_handler(CommandHandler("keys", keys_cmd))
    app.add_handler(CallbackQueryHandler(on_button, pattern=r"^ky:"))
    print("✅ /keys registered (key inventory, no values)")


# =============================================================
# CLI: python3 keys_view.py [--host pc] [--github] [id]
# =============================================================
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Key inventory: names, places, fingerprints, ages. Never values.")
    ap.add_argument("id", nargs="?", help="one key's details")
    ap.add_argument("--host", default=HOST, help="which inventory host this machine is (pi, pc)")
    ap.add_argument("--github", action="store_true", help="also list GitHub Actions secrets (needs GITHUB_TOKEN)")
    a = ap.parse_args(argv)
    if a.id:
        print(plain(detail(a.id, a.host)))
    else:
        print(plain(overview(a.host, github_secrets() if a.github else None)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
