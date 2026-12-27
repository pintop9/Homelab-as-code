"""
keys_alert.py — a Telegram message before a key or token expires, or when one stops working
=================================================================
Once a day (KEYS_ALERT_HOUR, the Pi's local time, and once a few minutes after the bot starts):

  1. Sign-in check of every key in keys_inventory.json that has a "probe" and is set on this
     machine. One cheap read-only call each, the value used in memory only:
       github     GET api.github.com/rate_limit (free, no rate limit). GitHub sends the token's
                  expiry date in the GitHub-Authentication-Token-Expiration header, so fine-grained
                  and classic tokens with an end date need nothing from you. 401 = stopped working.
       anthropic  GET api.anthropic.com/v1/models (free). 401/403 = stopped working.
       plex       GET plex.tv/api/v2/user. 401 = stopped working.
       tmdb       GET api.themoviedb.org/3/configuration. 401 = stopped working.
     A call that can't get through (no internet, a timeout, a 5xx) says nothing: no alert.
  2. Expiry dates: the ones you set with /keys expire <id> YYYY-MM-DD (keys_local.json) and the
     ones GitHub reported. A date you set wins; it stops counting once the key itself changes
     (its fingerprint), because it was the old key's date.
  3. One bundled message when something reaches a new step: 14, 7, 3 and 1 days before
     (KEYS_ALERT_DAYS), the day itself, expired, or stopped working. Expired and stopped-working
     keys are repeated every KEYS_ALERT_REPEAT_DAYS (3) until fixed, and a key that is fine again
     gets a ✅ line once. Nothing new = no message.

No value is ever printed, logged, stored or sent: the message names the key, its variable and file.
State: keys_alert_state.json next to the bot (git-ignored): {auto: {id: {expires, source, fails,
fp, checked}}, sent: {id: {stage, for, ts}}}. keys_view.py (/keys) reads "auto" to show the dates.

/keys check (or 🔔 Expiry check in /keys): every key with a date or a failed check, checked now.

Settings (.env, optional)
  KEYS_ALERT              on (default) | off       also 🎛 /features → 🔑 Key expiry alerts
  KEYS_ALERT_HOUR         9                        hour of the daily check (0-23, local time)
  KEYS_ALERT_DAYS         14,7,3,1                 days before the expiry date to send a message
  KEYS_ALERT_REPEAT_DAYS  3                        repeat expired / not working every N days
  KEYS_ALERT_PROBE        on | off                 off = dates only, no sign-in checks
"""
from __future__ import annotations

import asyncio
import datetime as dt
import html
import os
import threading
import time
import urllib.error
import urllib.request

import freezeguard
import keys_view

try:
    import alert_log as _alert_log
except Exception:  # noqa: BLE001 — the history is optional, alerts are not
    _alert_log = None


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def _int(name: str, default: int, low: int, high: int) -> int:
    try:
        return max(low, min(high, int(_env(name, str(default)))))
    except ValueError:
        return default


def enabled() -> bool:
    return _env("KEYS_ALERT", "on").lower() not in ("off", "0", "no", "false")


def probes_on() -> bool:
    return _env("KEYS_ALERT_PROBE", "on").lower() not in ("off", "0", "no", "false")


def warn_days() -> list[int]:
    out = set()
    for part in _env("KEYS_ALERT_DAYS", "14,7,3,1").split(","):
        try:
            n = int(part.strip())
        except ValueError:
            continue
        if 0 < n <= 365:
            out.add(n)
    return sorted(out, reverse=True) or [14, 7, 3, 1]


STATE = keys_view.AUTO
OWNER_ID = int(_env("TELEGRAM_ALLOWED_USER_ID", "0") or "0")
TIMEOUT = 15
_LOCK = threading.Lock()
SOURCE = {"github": "GitHub"}


# =============================================================
# 1. sign-in checks (value in memory only)
# =============================================================
def _get(url: str, headers: dict, timeout: float = TIMEOUT):
    """(status, headers) or (None, None) when the call couldn't get through. Never raises, and
    nothing it returns can hold the value: no URL, no exception text."""
    req = urllib.request.Request(url, headers={**headers, "User-Agent": "gsbot-keys-alert"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.headers
    except urllib.error.HTTPError as e:
        return e.code, e.headers
    except Exception:  # noqa: BLE001
        return None, None


def parse_gh_expiry(header: str | None) -> str | None:
    """'2027-01-15 12:00:00 UTC' (or +0000) → '2027-01-15'. None when absent or unreadable."""
    head = (header or "").strip()[:10]
    try:
        return dt.date.fromisoformat(head).isoformat()
    except ValueError:
        return None


def probe(kind: str, value: str) -> dict:
    """{state: ok|fails|unknown, expires?: YYYY-MM-DD, code?: int}."""
    if kind == "github":
        code, hdr = _get("https://api.github.com/rate_limit",
                         {"Authorization": f"Bearer {value}", "Accept": "application/vnd.github+json",
                          "X-GitHub-Api-Version": "2022-11-28"})
        if code == 200:
            return {"state": "ok", "expires": parse_gh_expiry(hdr.get("GitHub-Authentication-Token-Expiration"))}
        bad = (401,)
    elif kind == "anthropic":
        code, _ = _get("https://api.anthropic.com/v1/models?limit=1",
                       {"x-api-key": value, "anthropic-version": "2023-06-01"})
        bad = (401, 403)
    elif kind == "plex":
        code, _ = _get("https://plex.tv/api/v2/user",
                       {"X-Plex-Token": value, "X-Plex-Client-Identifier": "gsbot-keys-alert",
                        "Accept": "application/json"})
        bad = (401,)
    elif kind == "tmdb":
        if value.startswith("eyJ"):        # v4 read access token
            code, _ = _get("https://api.themoviedb.org/3/configuration", {"Authorization": f"Bearer {value}"})
        else:                              # v3 key: TMDb takes it only in the query string
            code, _ = _get("https://api.themoviedb.org/3/configuration?api_key="
                           + urllib.request.quote(value, safe=""), {})
        bad = (401,)
    else:
        return {"state": "unknown"}
    if code == 200:
        return {"state": "ok"}
    if code in bad:
        return {"state": "fails", "code": code}
    return {"state": "unknown", "code": code}


def forget_failures() -> None:
    """KEYS_ALERT_PROBE=off: nothing checks the keys any more, so an old "stopped working" can't be
    cleared by a later check. Drop it (dates GitHub reported stay until the key changes)."""
    with _LOCK:
        st = _load()
        changed = False
        for found in st["auto"].values():
            if isinstance(found, dict) and found.pop("fails", None):
                changed = True
        if changed:
            _save(st)


def _load() -> dict:
    st = keys_view._read_json(STATE, {})
    st["auto"] = st.get("auto") if isinstance(st.get("auto"), dict) else {}
    st["sent"] = st.get("sent") if isinstance(st.get("sent"), dict) else {}
    return st


def _save(st: dict) -> None:
    try:
        keys_view._write_json(STATE, st)
    except OSError as e:
        print(f"[keys_alert] can't save state: {e}")


def refresh(items: list[dict] | None = None, now: float | None = None, prober=probe) -> dict:
    """Run the sign-in check of every probed key set here; update and return state["auto"]."""
    now = now or time.time()
    items = keys_view.inventory() if items is None else items
    salt = keys_view._state()["salt"]
    found: dict[str, tuple] = {}
    removed: list[str] = []
    for e in items:
        kind = e.get("probe")
        if not kind or "env" not in (e.get("where") or {}):
            continue
        value = keys_view.env_value(e)
        if not value:
            removed.append(e["id"])       # taken out of .env: what was found for it no longer applies
            continue
        r = prober(kind, value)
        fp = keys_view.fingerprint(value, salt)
        found[e["id"]] = (r, fp, kind)
    with _LOCK:
        st = _load()
        auto = st["auto"]
        for kid, (r, fp, kind) in found.items():
            old = auto.get(kid) or {}
            if old.get("fp") != fp:
                old = {}                  # a new key: nothing known about it yet
            if r["state"] == "unknown":
                old.setdefault("fp", fp)  # couldn't tell: keep what we knew
                auto[kid] = old
                continue
            new = {"fp": fp, "checked": now}
            if r["state"] == "fails":
                new["fails"] = f"its service answers HTTP {r.get('code')}"
                if old.get("expires"):
                    new["expires"], new["source"] = old["expires"], old.get("source")
            elif r.get("expires"):
                new["expires"], new["source"] = r["expires"], SOURCE.get(kind, kind)
            auto[kid] = new
        for kid in removed + [k for k in auto if k not in {e["id"] for e in items}]:
            auto.pop(kid, None)           # not set here any more, or gone from the inventory
        _save(st)
    return auto


# =============================================================
# 2. what to say (pure: tested without a network)
# =============================================================
def stage_of(res: dict, today: dt.date, days: list[int]) -> tuple[str | None, str, int | None]:
    """(stage, for, days left). stage: fails | expired | today | "<n>" (n days or fewer) | None."""
    if res.get("fails"):
        return "fails", res["fails"], None
    exp = res.get("expires")
    if not exp:
        return None, "", None
    try:
        left = (dt.date.fromisoformat(exp) - today).days
    except ValueError:
        return None, "", None
    if left < 0:
        return "expired", exp, left
    if left == 0:
        return "today", exp, 0
    fit = [n for n in days if left <= n]
    return (str(min(fit)), exp, left) if fit else (None, exp, left)


def _where(e: dict) -> str:
    w = e.get("where") or {}
    if "env" in w:
        return f"{w['env'].get('var')} in {w['env'].get('file')}"
    if "gh_secret" in w:
        return f"GitHub secret {w['gh_secret']}"
    if "k8s" in w:
        return f"k8s Secret {w['k8s']}"
    return str(next(iter(w.values()), ""))


def _line(e: dict, res: dict, stage: str, left: int | None) -> tuple[int, str]:
    name = f"<b>{html.escape(e.get('name', e['id']))}</b> <code>{html.escape(e['id'])}</code>"
    where = html.escape(_where(e))
    src = res.get("expires_src")
    tag = "" if not src or src == "you" else f" (date from {html.escape(src)})"
    if stage == "fails":
        return 0, f"🔴 {name} stopped working: {html.escape(res['fails'])}. Replace it: {where}."
    if stage == "expired":
        return 1, f"🔴 {name} expired on {res['expires']}{tag}. Replace it: {where}."
    if stage == "today":
        return 2, f"🟠 {name} expires today ({res['expires']}){tag}. Replace it: {where}."
    when = "tomorrow" if left == 1 else f"in {left} days"
    icon = "🟠" if (left or 99) <= 3 else "🟡"
    return 3 + (left or 0), f"{icon} {name} expires {when} ({res['expires']}){tag}. {where}."


def evaluate(rows: list[tuple[dict, dict]], sent: dict, now: float, days: list[int],
             repeat_days: int) -> tuple[str | None, dict]:
    """(message or None, new sent). rows = keys_view check results. Never holds a value."""
    today = dt.datetime.fromtimestamp(now).date()
    new_sent: dict = {}
    out: list[tuple[int, str]] = []
    fine_again: list[str] = []
    for e, res in rows:
        kid = e["id"]
        stage, key, left = stage_of(res, today, days)
        old = sent.get(kid) or {}
        if stage is None:
            # ✅ only for a key that is set here and checked: a key taken out of .env isn't fine
            if old.get("stage") in ("fails", "expired", "today") and res.get("level") in ("ok", "warn"):
                fine_again.append(f"✅ <b>{html.escape(e.get('name', kid))}</b> <code>{html.escape(kid)}</code> is fine again.")
            continue
        due = old.get("stage") != stage or old.get("for") != key
        if not due and stage in ("fails", "expired"):
            due = now - float(old.get("ts") or 0) >= repeat_days * 86400
        if due:
            out.append(_line(e, res, stage, left))
            new_sent[kid] = {"stage": stage, "for": key, "ts": now}
        else:
            new_sent[kid] = old
    if not out and not fine_again:
        return None, new_sent
    lines = ["🔑 <b>Keys and tokens</b>"]
    lines += [t for _, t in sorted(out, key=lambda x: x[0])]
    lines += fine_again
    if out:
        lines.append("\n<i>/keys &lt;id&gt; says where a new one comes from. After you replace a key with an "
                     "end date: /keys expire &lt;id&gt; YYYY-MM-DD (GitHub tokens: read by themselves).</i>")
    return "\n".join(lines), new_sent


def run_check(now: float | None = None) -> tuple[str | None, dict]:
    """The daily check: sign-in checks, then (message or None, what to remember as sent).
    Nothing is remembered here: mark_sent() does that once the message got through."""
    now = now or time.time()
    if probes_on():
        refresh(now=now)
    else:
        forget_failures()
    rows, _ = keys_view._run_checks()
    with _LOCK:
        sent = _load()["sent"]
    return evaluate(rows, sent, now, warn_days(), _int("KEYS_ALERT_REPEAT_DAYS", 3, 1, 60))


def mark_sent(sent: dict) -> None:
    with _LOCK:
        st = _load()
        st["sent"] = sent
        _save(st)


def status_text(now: float | None = None) -> str:
    """/keys check: every key with an end date or a failed check, soonest first (sends nothing)."""
    now = now or time.time()
    if probes_on():
        refresh(now=now)
    else:
        forget_failures()
    rows, _ = keys_view._run_checks()
    today = dt.datetime.fromtimestamp(now).date()
    listed = []
    for e, res in rows:
        stage, _, left = stage_of(res, today, warn_days())
        if stage:
            listed.append(_line(e, res, stage, left))
        elif res.get("expires"):
            src = res.get("expires_src")
            tag = "" if not src or src == "you" else f" (from {html.escape(src)})"
            listed.append((1000 + (left or 0), f"🟢 <b>{html.escape(e.get('name', e['id']))}</b> "
                           f"<code>{html.escape(e['id'])}</code> expires {res['expires']}{tag}, in {left} days."))
    probed = [e["id"] for e, _ in rows if e.get("probe") and keys_view.env_value(e)]
    lines = ["🔔 <b>Key expiry check</b>"]
    lines += [t for _, t in sorted(listed, key=lambda x: x[0])] or ["Nothing expires soon and every checked key works."]
    no_date = [e["id"] for e, r in rows if e.get("can_expire") and not r.get("expires")
               and r.get("level") != "off" and not (e.get("probe") == "github" and r.get("fp"))]
    lines.append(f"\n<i>Sign-in checked now: {html.escape(', '.join(probed)) if probed else 'none set here'}"
                 + ("" if probes_on() else " (KEYS_ALERT_PROBE=off)") + ".</i>")
    if no_date:
        lines.append(f"<i>Made with an end date, but I don't know it: {html.escape(', '.join(no_date[:20]))}. "
                     "Set it once: /keys expire &lt;id&gt; YYYY-MM-DD.</i>")
    if not enabled():
        lines.append("<i>Daily messages are off (🎛 /features → 🔑 Key expiry alerts, or KEYS_ALERT).</i>")
    return "\n".join(lines)


# =============================================================
# 3. the daily job
# =============================================================
def local_zone():
    """The Pi's time zone with its DST rules (a fixed offset would fire an hour off after a
    clock change): TZ, then /etc/localtime's zoneinfo name, then /etc/timezone."""
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    names = [_env("TZ").lstrip(":")]
    try:
        link = os.path.realpath("/etc/localtime")
        if "zoneinfo/" in link:
            names.append(link.split("zoneinfo/", 1)[1])
    except OSError:
        pass
    try:
        with open("/etc/timezone", encoding="utf-8") as fh:
            names.append(fh.read().strip())
    except OSError:
        pass
    for name in names:
        if not name:
            continue
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            continue
    return dt.datetime.now().astimezone().tzinfo


async def alert_job(context) -> bool:
    """False = it failed (at the bot's start it is then tried again, freezeguard.run_at_start)."""
    from telegram.error import TelegramError
    try:
        text, sent = await asyncio.to_thread(run_check)
    except Exception as e:  # noqa: BLE001 — one bad check must not stop the bot
        print(f"[keys_alert] check failed: {type(e).__name__}")
        return False
    if text:
        try:
            await context.bot.send_message(OWNER_ID, text[:4000], parse_mode="HTML", disable_web_page_preview=True)
        except TelegramError as e:
            print(f"[keys_alert] send failed, tried again at the next check: {e}")
            return False                  # not marked as sent: the next check sends it again
        if _alert_log:
            _alert_log.note("keys", text)
    await asyncio.to_thread(mark_sent, sent)
    return True


def register(app) -> None:
    on = enabled() and app.job_queue and OWNER_ID
    if on:
        hour = _int("KEYS_ALERT_HOUR", 9, 0, 23)
        tz = local_zone()
        app.job_queue.run_daily(alert_job, time=dt.time(hour=hour, tzinfo=tz), name="keys_alert")
        freezeguard.run_at_start(app.job_queue, alert_job, when=180, name="keys_alert_start")
    print(f"✅ Key expiry alerts {f'daily at {hour:02d}:00' if on else 'off'}")


if __name__ == "__main__":
    print(keys_view.plain(status_text()))
