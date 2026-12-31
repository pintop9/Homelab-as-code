"""
availability.py — is every service the bot uses up right now?  (/services, and a summary in 📡 Status)
=================================================================
One look at everything the bot talks to, checked now, in parallel, each with a short
timeout (AVAIL_TIMEOUT seconds, default 4):

  🐳 Docker      every container on the Pi (and the media PC): running, paused, unhealthy or stopped
  🏠 On the Pi   Sonarr, Radarr, Jackett, qBittorrent, Plex, Jellyfin: any web answer = up;
                 Pi-hole: a real DNS lookup through it. An app is checked only when its
                 container runs on the Pi (or its URL is set in .env), so a role this
                 machine doesn't run, or an app only on the media PC, never shows as down.
  🖥 PC          Hermes, Hermes status and Ollama (when set in .env); the media PC over SSH
                 (when MEDIA_HOST is set)
  📦 Offsite box     its SSH port (the greeting, no login) and its qBittorrent web page
                 (from scripts/offsite/offsite.env)
  🌍 Internet    Telegram, GitHub, TVmaze, PrivIndex's site, and TMDb / Anthropic when
                 their keys are set

Left out on purpose: Kometa and every container in CONTAINER_SCHEDULE (they run on a
schedule, so "stopped" is normal for them), plus any name in AVAILABILITY_SKIP
(comma-separated).

Read-only and free: a check only opens the address and reads the first answer line. No key,
token, password or login is ever sent, and no redirect is followed. Plain http.client is used
on purpose, so these checks don't fill /apilogs with calls that aren't real work.

/status shows one line for the count and one per problem; /services shows the whole list.
availability_alerts.py runs the same checks every 2 minutes and messages when one goes down or comes back.
"""
from __future__ import annotations

import html
import http.client
import os
import re
import socket
import ssl
import subprocess
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

import features

HERE = os.path.dirname(os.path.abspath(__file__))

ICON = {"up": "🟢", "paused": "⏸", "warn": "🟠", "down": "🔴"}
GROUPS = [("docker", "🐳 Docker"), ("pi", "🏠 On the Pi"), ("pc", "🖥 PC"),
          ("offsite", "📦 Offsite box"), ("internet", "🌍 Internet")]
ALWAYS_SKIP = {"kometa"}

# app → (label, container, URL env var, default URL)
LOCAL_APPS = [
    ("sonarr", "Sonarr", "sonarr", "SONARR_URL", "http://127.0.0.1:8989"),
    ("radarr", "Radarr", "radarr", "RADARR_URL", "http://127.0.0.1:7878"),
    ("jackett", "Jackett", "jackett", "JACKETT_HOST", "http://127.0.0.1:9117"),
    ("qbittorrent", "qBittorrent", "qbittorrent", "QBIT_URL", "http://127.0.0.1:8080"),
    ("plex", "Plex", "plex", "PLEX_URL", "http://127.0.0.1:32400"),
    ("jellyfin", "Jellyfin", "jellyfin", "JELLYFIN_URL", "http://127.0.0.1:8096"),
]


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def timeout_s() -> float:
    try:
        return max(1.0, min(15.0, float(_env("AVAIL_TIMEOUT", "4"))))
    except ValueError:
        return 4.0


# =============================================================
# what to leave out
# =============================================================
def _retired() -> set[str]:
    """Offsite box only: the Pi's qBittorrent (container and app), which nothing uses any more. It is
    not checked, and not named among what was left out either."""
    try:
        import torrent2
        if torrent2.offsite_only():
            return {"qbittorrent", _env("QBIT_CONTAINER", "qbittorrent").lower()}
    except Exception:  # noqa: BLE001 — outside the bot: check everything, as before
        pass
    return set()


def skipped_names() -> set[str]:
    """Kometa, every container in CONTAINER_SCHEDULE, and AVAILABILITY_SKIP (and _retired)."""
    out = set(ALWAYS_SKIP) | _retired()
    sched = _env("CONTAINER_SCHEDULE", "kometa=02:50-07:00")
    if sched.lower() not in ("off", "none", "0", "no"):
        for entry in re.split(r"[;,\n]", sched):
            name = entry.partition("=")[0].strip()
            if name and "=" in entry:
                out.add(name.lower())
    for name in _env("AVAILABILITY_SKIP").split(","):
        if name.strip():
            out.add(name.strip().lower())
    return out


# =============================================================
# 🐳 containers (the list comes from gsbot2.list_containers)
# =============================================================
def container_state(status: str) -> tuple[str, str]:
    """docker ps Status text → (state, detail)."""
    low = (status or "").lower()
    if low.startswith("up"):
        if "(paused)" in low:
            return "paused", "paused"
        if "unhealthy" in low:
            return "warn", "running but unhealthy"
        if "health: starting" in low:
            return "warn", "still starting"
        return "up", ""
    if low.startswith("restarting"):
        return "down", "keeps restarting"
    if low.startswith("created"):
        return "down", "created, never started"
    m = re.match(r"exited \((-?\d+)\) (.+)", low)
    if m:
        return "down", f"stopped {m.group(2)} (exit code {m.group(1)})"
    return "down", status or "stopped"


def container_results(containers: list, skip: set[str], remote: bool = False) -> list[dict]:
    out = []
    for c in containers:
        name = c.get("name", "")
        if name.lower() in skip:
            continue
        state, detail = container_state(c.get("status", ""))
        label = f"{c.get('host', '')} · {name}" if remote else name
        out.append({"group": "docker", "name": label, "state": state, "detail": detail, "ms": None})
    return out


# =============================================================
# the probes
# =============================================================
def http_probe(url: str, timeout: float) -> tuple[str, str, int | None]:
    """Open the address, read the status line only. Any answer below 500 = up (a login page,
    401 or a redirect still proves the app answers). Never sends credentials."""
    try:
        p = urllib.parse.urlsplit(url)
        host, port = p.hostname, p.port
    except ValueError:
        return "down", "bad address", None
    if p.scheme not in ("http", "https") or not host:
        return "down", "bad address", None
    path = p.path or "/"
    t0 = time.monotonic()
    try:
        if p.scheme == "https":
            conn = http.client.HTTPSConnection(host, port, timeout=timeout,
                                               context=ssl.create_default_context())
        else:
            conn = http.client.HTTPConnection(host, port, timeout=timeout)
        try:
            conn.request("GET", path, headers={"User-Agent": "gsbot-availability"})
            code = conn.getresponse().status
        finally:
            conn.close()
    except ssl.SSLCertVerificationError:
        return "down", "certificate error", None
    except (socket.timeout, TimeoutError):
        return "down", f"no answer in {timeout:.0f} s", None
    except ConnectionRefusedError:
        return "down", "refused (not running?)", None
    except socket.gaierror:
        return "down", "name not found (DNS)", None
    except OSError as e:
        return "down", _short_error(e), None
    except http.client.HTTPException as e:
        return "down", f"bad answer ({type(e).__name__})", None
    ms = int((time.monotonic() - t0) * 1000)
    if code >= 500:
        return "warn", f"answers, but with error {code}", ms
    return "up", "", ms


def tcp_probe(host: str, port: int, timeout: float, expect: bytes = b"") -> tuple[str, str, int | None]:
    """Connect; with expect, read the greeting (SSH says "SSH-2.0-…" before any login)."""
    t0 = time.monotonic()
    try:
        with socket.create_connection((host, port), timeout=timeout) as s:
            ms = int((time.monotonic() - t0) * 1000)
            if expect:
                s.settimeout(timeout)
                greeting = s.recv(64)
                if not greeting.startswith(expect):
                    return "warn", "port open, but no SSH greeting", ms
    except (socket.timeout, TimeoutError):
        return "down", f"no answer in {timeout:.0f} s", None
    except ConnectionRefusedError:
        return "down", "refused", None
    except socket.gaierror:
        return "down", "name not found (DNS)", None
    except OSError as e:
        return "down", _short_error(e), None
    return "up", "", ms


def dns_probe(server: str, timeout: float) -> tuple[str, str, int | None]:
    """A real lookup through Pi-hole (dnsguard's resolver)."""
    import dnsguard
    t0 = time.monotonic()
    got = dnsguard.lookup(_env("DNS_GUARD_NAME", "cloudflare.com") or "cloudflare.com",
                          server, timeout=min(timeout, 3.0))
    ms = int((time.monotonic() - t0) * 1000)
    if got.get("ok"):
        return "up", "", ms
    if got.get("rcode"):
        return "warn", f"answers, but {got['rcode']}", ms
    return "down", got.get("error") or "no answer", None


def ssh_alias_probe(alias: str, timeout: float) -> tuple[str, str, int | None]:
    """The media PC is an ssh alias (only ssh knows its address): `ssh <alias> true`."""
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9._@-]{0,252}$", alias or ""):
        return "down", "bad MEDIA_HOST", None
    t0 = time.monotonic()
    try:
        r = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={int(timeout)}",
                            alias, "--", "true"], capture_output=True, text=True, timeout=timeout + 4)
    except subprocess.TimeoutExpired:
        return "down", f"no answer in {timeout:.0f} s", None
    except OSError as e:
        return "down", _short_error(e), None
    if r.returncode == 0:
        return "up", "", int((time.monotonic() - t0) * 1000)
    last = (r.stderr or "").strip().splitlines()
    return "down", (last[-1][:80] if last else f"ssh exit code {r.returncode}"), None


def _short_error(e: Exception) -> str:
    text = str(getattr(e, "strerror", "") or e) or type(e).__name__
    low = text.lower()
    if "no route" in low or "unreachable" in low:
        return "can't reach it (off or asleep?)"
    return text[:80]


# =============================================================
# which probes, from the settings
# =============================================================
def offsite_settings(path: str = "") -> dict:
    """OFFSITE_SSH_HOST / _PORT and OFFSITE_QBIT_URL from offsite.env (no secret is read).
    {} when the offsite box is switched off in 🎛 Features (and no path is given)."""
    if not path and not features.on("offsite"):
        return {}
    path = path or _env("OFFSITE_ENV", os.path.join(HERE, "..", "offsite", "offsite.env"))
    want = ("OFFSITE_SSH_HOST", "OFFSITE_SSH_PORT", "OFFSITE_QBIT_URL")
    out = {}
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                k, sep, v = line.strip().partition("=")
                k = k.strip()
                if not sep or k not in want:
                    continue
                v = v.strip()
                quoted = re.match(r"""^(["'])(.*?)\1(\s+#.*)?$""", v)   # "value"  # comment
                if quoted:
                    v = quoted.group(2)
                else:
                    v = "" if v.startswith("#") else re.split(r"\s+#", v, maxsplit=1)[0].strip()
                out[k] = v
    except OSError:
        return {}
    return out


def _with_port(url: str, port: int) -> str:
    return re.sub(r"(//[^/:]+)(:\d+)?(/.*)?$", rf"\g<1>:{port}", url) if url else ""


def build_probes(container_names: set[str], skip: set[str], offsite: dict | None = None) -> list[dict]:
    """[{group, name, kind, target}] for everything set up on this machine."""
    names = {n.lower() for n in container_names}
    probes: list[dict] = []

    def add(group, name, kind, target):
        probes.append({"group": group, "name": name, "kind": kind, "target": target})

    for _key, label, container, env, default in LOCAL_APPS:
        if container in skip:
            continue
        url = _env(env)
        if url or container in names:
            add("pi", label, "http", (url or default).rstrip("/"))
    if "pihole" not in skip and ("pihole" in names or _env("DNS_GUARD_SERVER")):
        add("pi", "Pi-hole (DNS)", "dns", _env("DNS_GUARD_SERVER", "127.0.0.1:53"))

    hermes = _env("HERMES_URL").rstrip("/")
    if hermes:
        add("pc", "Hermes", "http", hermes)
        status_env = _env("HERMES_STATUS_URL").rstrip("/")
        if status_env != "off":
            add("pc", "Hermes status", "http", status_env or _with_port(hermes, 8084))
    ollama = (_env("LOCAL_AI_URL") or _env("HERMES_OLLAMA_URL") or _with_port(hermes, 11434)).rstrip("/")
    if ollama:
        add("pc", "Ollama (local AI)", "http", ollama)
    if _env("MEDIA_HOST"):
        add("pc", "Media PC (SSH)", "ssh_alias", _env("MEDIA_HOST"))

    sb = offsite_settings() if offsite is None else offsite
    if sb.get("OFFSITE_SSH_HOST"):
        try:
            port = int(sb.get("OFFSITE_SSH_PORT") or 22)
        except ValueError:
            port = 22
        add("offsite", "Offsite box (SSH)", "ssh_port", (sb["OFFSITE_SSH_HOST"], port))
    if sb.get("OFFSITE_QBIT_URL"):
        add("offsite", "Offsite box qBittorrent", "http", sb["OFFSITE_QBIT_URL"].rstrip("/"))

    add("internet", "Telegram", "http", "https://api.telegram.org")
    add("internet", "GitHub", "http", "https://api.github.com")
    add("internet", "TVmaze", "http", _env("TVMAZE_URL", "https://api.tvmaze.com").rstrip("/"))
    if _env("JACKETT_API_KEY") or "jackett" in names:
        add("internet", "PrivIndex (site)", "http", "https://www.privindex.example")
    if _env("TMDB_API_KEY"):
        add("internet", "TMDb", "http", "https://api.themoviedb.org")
    if _env("ANTHROPIC_API_KEY"):
        add("internet", "Anthropic", "http", "https://api.anthropic.com")
    return probes


def run_probe(p: dict, timeout: float) -> dict:
    kind, target = p["kind"], p["target"]
    try:
        if kind == "http":
            state, detail, ms = http_probe(target, timeout)
        elif kind == "dns":
            state, detail, ms = dns_probe(target, timeout)
        elif kind == "ssh_port":
            state, detail, ms = tcp_probe(target[0], target[1], timeout, expect=b"SSH-")
        elif kind == "ssh_alias":
            state, detail, ms = ssh_alias_probe(target, timeout)
        else:
            state, detail, ms = "down", "unknown check", None
    except Exception as e:  # noqa: BLE001 — one broken check never hides the others
        state, detail, ms = "down", f"check failed: {type(e).__name__}", None
    return {"group": p["group"], "name": p["name"], "state": state, "detail": detail, "ms": ms}


def check_all(containers: list, remote: bool = False) -> tuple[list[dict], list[str]]:
    """(results, names left out). Never raises."""
    skip = skipped_names()
    results = container_results(containers, skip, remote)
    if not containers:
        results.append({"group": "docker", "name": "Docker", "state": "down",
                        "detail": "no containers found (is Docker running?)", "ms": None})
    elif remote and not any(c.get("host_id", "pi") == "pi" for c in containers):
        # the media PC answered, the Pi didn't: don't let its containers hide that
        results.append({"group": "docker", "name": "Docker on the Pi", "state": "down",
                        "detail": "no containers found (is Docker running?)", "ms": None})
    # only this machine's containers make an app worth checking at its default 127.0.0.1 address:
    # one that runs only on the media PC is checked through its URL in .env, else by its container
    local = {c.get("name", "") for c in containers if c.get("host_id", "pi") == "pi"}
    probes = build_probes(local, skip)
    if probes:
        t = timeout_s()
        with ThreadPoolExecutor(max_workers=min(16, len(probes))) as ex:
            results += list(ex.map(lambda p: run_probe(p, t), probes))
    soften_hermes_status(results)
    present = {c.get("name", "").lower() for c in containers}
    left_out = sorted(n for n in skip if n in present and n not in _retired())
    return results, left_out


def soften_hermes_status(results: list[dict]) -> None:
    """Hermes answers but its status helper (hermes-status, port 8084) doesn't: Hermes works, only the
    cluster lines of /hermes status are missing. Show that as 🟠, not a red "Hermes ... down"."""
    up = {r["name"]: r["state"] for r in results}
    for r in results:
        if r["name"] == "Hermes status" and r["state"] == "down" and up.get("Hermes") == "up":
            r["state"] = "warn"
            r["detail"] = (f"{r['detail']}: Hermes itself answers; only the status helper is off, so "
                           "/hermes status lacks the cluster part. On the PC (WSL): "
                           "systemctl --user restart hermes-status")


# =============================================================
# 🖼 rendering
# =============================================================
def counts(results: list[dict]) -> dict:
    out = {"up": 0, "paused": 0, "warn": 0, "down": 0}
    for r in results:
        out[r["state"]] = out.get(r["state"], 0) + 1
    return out


def _count_line(results: list[dict]) -> str:
    c = counts(results)
    parts = [f"🟢 {c['up']} up"]
    if c["paused"]:
        parts.append(f"⏸ {c['paused']} paused")
    if c["warn"]:
        parts.append(f"🟠 {c['warn']} need a look")
    parts.append(f"🔴 {c['down']} down")
    return " · ".join(parts)


def _problem_line(r: dict) -> str:
    detail = f": {html.escape(r['detail'])}" if r.get("detail") else ""
    return f"{ICON[r['state']]} <b>{html.escape(r['name'])}</b>{detail}"


def render_compact(results: list[dict]) -> str:
    """For 📡 Status: the count, then one line per service that isn't plainly up."""
    if not results:
        return "🚦 <b>Services</b>: <i>nothing to check</i>"
    lines = [f"🚦 <b>Services</b>  {_count_line(results)}"]
    order = {"down": 0, "warn": 1, "paused": 2}
    for r in sorted((r for r in results if r["state"] != "up"), key=lambda r: order[r["state"]]):
        lines.append("   " + _problem_line(r))
    return "\n".join(lines)


def render_full(results: list[dict], left_out: list[str], when: str = "") -> str:
    """For /services: every group, problems first, then the ones that are up."""
    when = when or time.strftime("%H:%M")
    parts = [f"🚦 <b>Is everything up?</b>  <i>checked {html.escape(when)}</i>\n{_count_line(results)}"]
    for key, title in GROUPS:
        group = [r for r in results if r["group"] == key]
        if not group:
            continue
        lines = [f"<b>{title}</b>"]
        for r in group:
            if r["state"] != "up":
                lines.append(_problem_line(r))
        ups = [r for r in group if r["state"] == "up"]
        if ups:
            names = [html.escape(r["name"]) + (f" <i>{r['ms']} ms</i>" if r.get("ms") is not None else "")
                     for r in ups]
            lines.append("🟢 " + " · ".join(names))
        parts.append("\n".join(lines))
    if left_out:
        parts.append("⏰ <i>Not checked (they run on a schedule or are set to skip): "
                     + ", ".join(html.escape(n) for n in left_out) + "</i>")
    return "\n\n".join(parts)
