"""
grafana_alerts.py — does Grafana send the Pi's plain number alerts, so the bot can skip its own?
=================================================================
Grafana (monitoring/grafana/provisioning/alerting/rules.yml) already watches disk use, a drive
going read-only, heat, memory and load, and sends them to Telegram. While it does, the bot
running the same checks every minute is wasted work on the Pi. So these bot checks pause
while Grafana handles them:

  gsbot2.py   💽 Disk almost full (disk_full) and 🔒 Mount went read-only (mount_readonly)
  hermes.py   the minute health watch's CPU load, RAM, temperature and disk-use checks

Everything with buttons or that Grafana can't see stays in the bot: 🩺 auto-diagnose (missing
drives, stopped containers), 🚦 service down / back (offsite box, internet, PC, apps, with log and
restart buttons), the freeze watch, Plex up/down, new videos, mounts that disappear, Hermes's
crash / OOM / under-voltage checks.

ALERTS_VIA_GRAFANA (scripts/gsbot/.env)
  auto  (default) Grafana handles them only when all of these hold, checked every 5 minutes:
        - the repo's .env has GRAFANA_TELEGRAM_BOT_TOKEN and GRAFANA_TELEGRAM_CHAT_ID filled in
          (else Grafana sends nothing: telegram.yml)
        - the media drives are on the Pi (MEDIA_HOST empty): Grafana only sees the Pi
        - Grafana answers on GRAFANA_URL (default http://127.0.0.1:3000) /api/health.
          It must fail 3 checks in a row (15 min) before the bot takes over again, so a
          Grafana restart (a deploy) doesn't flip it back and forth.
  on    the bot never runs these checks (you trust Grafana)
  off   the bot always runs them, as before

The two Telegram values are only checked for being filled in; they are never printed or logged.
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.request


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name, default) or "").strip()


BOT_DIR = os.path.dirname(os.path.abspath(__file__))
CHECK_EVERY = 300           # seconds between looks at .env and Grafana's health
FAILS_BEFORE_TAKEOVER = 3   # Grafana unanswered this many looks in a row → the bot checks again
PLACEHOLDERS = {"", "not-set", "0"}   # docker-compose.yml's stand-ins while .env is empty

_lock = threading.Lock()
_state = {"at": 0.0, "active": False, "why": "not checked yet", "fails": 0}


def mode() -> str:
    v = _env("ALERTS_VIA_GRAFANA", "auto").lower()
    return v if v in ("auto", "on", "off") else "auto"


def grafana_url() -> str:
    return (_env("GRAFANA_URL", "") or "http://127.0.0.1:3000").rstrip("/")


def _repo_dir() -> str:
    d = BOT_DIR
    while d != os.path.dirname(d):
        if os.path.isdir(os.path.join(d, ".git")):
            return d
        d = os.path.dirname(d)
    return _env("GSBOT_REPO_DIR", "") or os.path.abspath(os.path.join(BOT_DIR, "..", ".."))


def _read_env_file(path: str, keys: tuple[str, ...]) -> dict:
    """Only the asked keys from a KEY=VALUE file; {} when it can't be read."""
    out: dict = {}
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                if k.startswith("export "):
                    k = k[len("export "):].strip()
                if k in keys:
                    v = v.split(" #", 1)[0].strip().strip('"').strip("'").strip()
                    out[k] = v
    except OSError:
        return {}
    return out


def telegram_configured(env_path: str | None = None) -> bool:
    """Both Grafana Telegram values are filled in (not the compose stand-ins)."""
    keys = ("GRAFANA_TELEGRAM_BOT_TOKEN", "GRAFANA_TELEGRAM_CHAT_ID")
    vals = _read_env_file(env_path or os.path.join(_repo_dir(), ".env"), keys)
    return all(vals.get(k, "") not in PLACEHOLDERS for k in keys)


def _media_remote() -> bool:
    try:
        import media_host
        return media_host.remote()
    except Exception:  # noqa: BLE001
        return bool(_env("MEDIA_HOST", ""))


def grafana_up(url: str | None = None, timeout: float = 3.0) -> bool:
    try:
        with urllib.request.urlopen(f"{url or grafana_url()}/api/health", timeout=timeout) as r:
            if r.status != 200:
                return False
            body = json.loads(r.read(4096) or b"{}")
            return str(body.get("database", "ok")).lower() == "ok"
    except Exception:  # noqa: BLE001 — down, refused, timed out, bad JSON: all "not answering"
        return False


def _decide() -> tuple[bool, str]:
    if _media_remote():
        _state["fails"] = 0
        return False, "the media drives are on another machine, which Grafana doesn't watch"
    if not telegram_configured():
        _state["fails"] = 0
        return False, "Grafana's Telegram settings are empty in the repo's .env"
    if grafana_up():
        _state["fails"] = 0
        return True, "Grafana sends them"
    _state["fails"] += 1
    if _state["active"] and _state["fails"] < FAILS_BEFORE_TAKEOVER:
        return True, f"Grafana not answering ({_state['fails']} check(s)), still waiting"
    return False, "Grafana isn't answering"


def status(now: float | None = None) -> tuple[bool, str]:
    """(Grafana handles the plain number alerts, why). Looks again at most every CHECK_EVERY
    seconds; may wait up to 3 s for Grafana, so call it from a thread, not the event loop."""
    m = mode()
    if m == "on":
        return True, "ALERTS_VIA_GRAFANA=on"
    if m == "off":
        return False, "ALERTS_VIA_GRAFANA=off"
    now = time.time() if now is None else now
    with _lock:
        if now - _state["at"] < CHECK_EVERY:
            return _state["active"], _state["why"]
        active, why = _decide()
        was = _state["active"]
        _state.update(at=now, active=active, why=why)
    if active != was:
        print(f"[GRAFANA_ALERTS] {'Grafana handles' if active else 'bot handles'} "
              f"disk/read-only/heat/memory/load alerts: {why}")
    return active, why


def active() -> bool:
    return status()[0]


def cached() -> tuple[bool, str]:
    """The last answer, without looking again (safe on the event loop)."""
    m = mode()
    if m == "on":
        return True, "ALERTS_VIA_GRAFANA=on"
    if m == "off":
        return False, "ALERTS_VIA_GRAFANA=off"
    return _state["active"], _state["why"]
