#!/usr/bin/env python3
"""The Pi's uplink as Prometheus metrics, and as one JSON answer for the bot.

"Is the internet all right?" split into the parts that fail separately, probed every
PROBE_SECONDS from inside the Pi (host network, so the router is the Pi's real gateway):

  router    a TCP connect to the default gateway (answered or refused both mean "it's there")
  internet  TCP connects to a few well-known addresses (no DNS needed)
  dns       one name lookup through the Pi's own resolver, a new name each time so no cache answers
  tunnel    how many connections cloudflared holds (its own /ready page), when it runs
  public    Jellyfin's public address, fetched from the Pi: out to Cloudflare and back in
  loss      the share of TCP segments the Pi had to send again (/proc/net/snmp)

Written after 2026-12-23: for an hour the Pi re-sent 10-39% of what it sent, every outgoing
connection failed together, and nothing on the Pi said "the line is bad".

State, worst first: router (can't reach it) > internet (router fine, nothing beyond answers) >
dns > tunnel (cloudflared runs but holds no connection) > public (the address doesn't answer) >
degraded (answers, but probes fail or are slow, or many segments are re-sent) > ok.

Standard library only. Settings (all optional):
  LISTEN                 address:port (default 127.0.0.1:9104)
  UPLINK_PROBE_SECONDS   30
  UPLINK_TIMEOUT         5      seconds one probe may take
  UPLINK_TARGETS         1.1.1.1:443,8.8.8.8:443,9.9.9.9:443
  UPLINK_ROUTER          the default gateway (from /proc/net/route) unless set
  UPLINK_ROUTER_PORTS    53,80  tried in order; the first that answers or refuses counts
  UPLINK_DNS_NAME        cloudflare.com ("none" = skip)
  UPLINK_PUBLIC_URL      e.g. https://jellyfin.example.com/health ("none" or empty = skip)
  UPLINK_TUNNEL_READY    http://127.0.0.1:20241/ready (cloudflared --metrics; "none" = skip)
  UPLINK_LOSS_PCT        5      re-sent segments, percent, from which the line counts as degraded
  UPLINK_SLOW_SECONDS    0.9    a connect this slow needed a second try on the wire
"""
from __future__ import annotations

import json
import os
import random
import socket
import string
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def _env(name: str, default: str) -> str:
    return (os.environ.get(name) or default).strip()


def _num(name: str, default: float) -> float:
    try:
        v = float(_env(name, str(default)))
        return v if v > 0 else default
    except ValueError:
        return default


PROBE_SECONDS = _num("UPLINK_PROBE_SECONDS", 30)
TIMEOUT = _num("UPLINK_TIMEOUT", 5)
TARGETS = [t.strip() for t in _env("UPLINK_TARGETS", "1.1.1.1:443,8.8.8.8:443,9.9.9.9:443").split(",") if t.strip()]
ROUTER = _env("UPLINK_ROUTER", "")
ROUTER_PORTS = [int(p) for p in _env("UPLINK_ROUTER_PORTS", "53,80").split(",") if p.strip().isdigit()] or [53, 80]
DNS_NAME = _env("UPLINK_DNS_NAME", "cloudflare.com")
PUBLIC_URL = _env("UPLINK_PUBLIC_URL", "")
TUNNEL_READY = _env("UPLINK_TUNNEL_READY", "http://127.0.0.1:20241/ready")
LOSS_PCT = _num("UPLINK_LOSS_PCT", 5)
SLOW_SECONDS = _num("UPLINK_SLOW_SECONDS", 0.9)
WINDOW = 10                 # rounds the ratios look back over (5 minutes at 30 s)
MIN_SEGMENTS = 200          # fewer sent segments than this in the window say nothing about loss
HISTORY = 120               # rounds kept for /status (an hour at 30 s)

STATES = ("ok", "degraded", "public", "tunnel", "dns", "internet", "router")

# name → (type, help). The dashboard test checks every pi_uplink_* it uses is here.
METRICS = {
    "pi_uplink_up":                 ("gauge", "1 if a probe round finished in the last three intervals"),
    "pi_uplink_state":              ("gauge", "1 for the current state: ok, degraded, public, tunnel, dns, internet, router"),
    "pi_uplink_router_ok":          ("gauge", "1 if the default gateway answered"),
    "pi_uplink_internet_ok":        ("gauge", "1 if at least one internet target answered"),
    "pi_uplink_dns_ok":             ("gauge", "1 if the Pi's resolver answered a new name"),
    "pi_uplink_public_ok":          ("gauge", "1 if the public address answered through the tunnel"),
    "pi_uplink_tunnel_connections": ("gauge", "Connections cloudflared holds to Cloudflare"),
    "pi_uplink_probe_ok":           ("gauge", "1 if this probe answered"),
    "pi_uplink_probe_seconds":      ("gauge", "How long this probe took"),
    "pi_uplink_success_ratio":      ("gauge", "Share of internet probes answered over the last rounds"),
    "pi_uplink_tcp_retrans_ratio":  ("gauge", "Share of TCP segments sent again over the last rounds"),
    "pi_uplink_last_probe_timestamp_seconds": ("gauge", "When the last probe round finished"),
}


# ---------------------------------------------------------------- probes
def tcp_reach(host: str, port: int, timeout: float) -> tuple[bool, float]:
    """(answered, seconds). A refused connection is an answer: the host is there."""
    start = time.monotonic()
    try:
        with socket.create_connection((host, port), timeout=timeout):
            pass
        return True, time.monotonic() - start
    except ConnectionRefusedError:
        return True, time.monotonic() - start
    except OSError:
        return False, time.monotonic() - start


def default_gateway(route_text: str) -> str:
    """The default route's gateway from /proc/net/route's text, "" when there is none."""
    for ln in route_text.splitlines()[1:]:
        f = ln.split()
        try:
            if len(f) > 3 and f[1] == "00000000" and int(f[3], 16) & 2:
                return socket.inet_ntoa(bytes.fromhex(f[2])[::-1])
        except (ValueError, OSError):
            continue
    return ""


def router_host() -> str:
    if ROUTER:
        return ROUTER
    try:
        with open("/proc/net/route", encoding="ascii") as fh:
            return default_gateway(fh.read())
    except OSError:
        return ""


def probe_router(host: str) -> tuple[bool, float]:
    took = 0.0
    for port in ROUTER_PORTS:
        ok, took = tcp_reach(host, port, min(TIMEOUT, 3))
        if ok:
            return True, took
    return False, took


def probe_dns(name: str, timeout: float) -> tuple[bool, float]:
    """Ask the Pi's resolver for a name nobody asked before. An answer of "no such name" is an
    answer; only "try again later" or silence means the resolver couldn't reach its upstream."""
    label = "".join(random.choice(string.ascii_lowercase) for _ in range(12))
    result: list[bool] = []

    def ask() -> None:
        try:
            socket.getaddrinfo(f"{label}.{name}", 443)
            result.append(True)
        except socket.gaierror as e:
            result.append(e.errno != socket.EAI_AGAIN)
        except OSError:
            result.append(False)

    start = time.monotonic()
    t = threading.Thread(target=ask, daemon=True)
    t.start()
    t.join(timeout)
    return (bool(result) and result[0]), time.monotonic() - start


def probe_url(url: str, timeout: float) -> tuple[bool, float, int]:
    """(answered with a 2xx or 3xx, seconds, HTTP status or 0)."""
    start = time.monotonic()
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "pi-uplink-check"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return 200 <= r.status < 400, time.monotonic() - start, r.status
    except urllib.error.HTTPError as e:
        return False, time.monotonic() - start, e.code
    except Exception:  # noqa: BLE001  (timeouts, TLS, DNS: all "didn't answer")
        return False, time.monotonic() - start, 0


def tunnel_connections(url: str, timeout: float = 3) -> int | None:
    """cloudflared's readyConnections, or None when cloudflared isn't there to ask."""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            body = r.read(4096)
    except urllib.error.HTTPError as e:      # /ready answers 503 with the same JSON when not ready
        body = e.read(4096)
    except Exception:  # noqa: BLE001
        return None
    try:
        return int(json.loads(body).get("readyConnections", 0))
    except (ValueError, TypeError, AttributeError):
        return None


def tcp_counters(snmp_text: str) -> tuple[int, int] | None:
    """(segments sent, segments sent again) from /proc/net/snmp's text."""
    rows = [ln.split() for ln in snmp_text.splitlines() if ln.startswith("Tcp:")]
    if len(rows) < 2:
        return None
    try:
        vals = dict(zip(rows[0][1:], rows[1][1:]))
        return int(vals["OutSegs"]), int(vals["RetransSegs"])
    except (KeyError, ValueError):
        return None


def read_tcp_counters() -> tuple[int, int] | None:
    try:
        with open("/proc/net/snmp", encoding="ascii") as fh:
            return tcp_counters(fh.read())
    except OSError:
        return None


# ---------------------------------------------------------------- deciding
def classify(r: dict) -> str:
    """One round's result → the state. Pure: tests feed it rounds."""
    if r.get("router") is False:
        return "router"
    targets = r.get("targets") or []
    if targets and not any(t["ok"] for t in targets):
        return "internet"
    if r.get("dns") is False:
        return "dns"
    if r.get("tunnel") == 0:
        return "tunnel"
    if r.get("public") is False:
        return "public"
    if any(not t["ok"] or t["seconds"] >= SLOW_SECONDS for t in targets):
        return "degraded"
    loss = r.get("retrans_ratio")
    if loss is not None and loss * 100 >= LOSS_PCT:
        return "degraded"
    return "ok"


def ratios(rounds) -> tuple[float | None, float | None]:
    """(share of internet probes answered, share of segments re-sent) over these rounds."""
    sent = sum(len(r.get("targets") or []) for r in rounds)
    answered = sum(1 for r in rounds for t in (r.get("targets") or []) if t["ok"])
    out = sum(r.get("segs_out") or 0 for r in rounds)
    again = sum(r.get("segs_again") or 0 for r in rounds)
    return (answered / sent if sent else None), (again / out if out >= MIN_SEGMENTS else None)


# ---------------------------------------------------------------- the loop
class Monitor:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.rounds: deque = deque(maxlen=WINDOW)
        self.history: deque = deque(maxlen=HISTORY)
        self.latest: dict | None = None
        self.state = ""
        self.since = 0.0
        self._last_counters: tuple[int, int] | None = None

    def probe_once(self) -> dict:
        r: dict = {"at": time.time()}
        host = router_host()
        r["router_host"] = host
        if host:
            r["router"], r["router_seconds"] = probe_router(host)
        targets = []
        for t in TARGETS:
            h, _, p = t.rpartition(":")
            ok, took = tcp_reach(h or t, int(p) if p.isdigit() else 443, TIMEOUT)
            targets.append({"target": t, "ok": ok, "seconds": took})
        r["targets"] = targets
        if DNS_NAME.lower() != "none":
            r["dns"], r["dns_seconds"] = probe_dns(DNS_NAME, TIMEOUT)
        if TUNNEL_READY.lower() != "none":
            n = tunnel_connections(TUNNEL_READY)
            if n is not None:
                r["tunnel"] = n
        if PUBLIC_URL and PUBLIC_URL.lower() != "none":
            r["public"], r["public_seconds"], r["public_status"] = probe_url(PUBLIC_URL, TIMEOUT * 2)
        now = read_tcp_counters()
        if now and self._last_counters and now[0] >= self._last_counters[0]:
            r["segs_out"] = now[0] - self._last_counters[0]
            r["segs_again"] = max(0, now[1] - self._last_counters[1])
        self._last_counters = now or self._last_counters
        return r

    def record(self, r: dict) -> None:
        with self.lock:
            self.rounds.append(r)
            r["success_ratio"], r["retrans_ratio"] = ratios(self.rounds)
            state = classify(r)
            if state != self.state:
                self.state, self.since = state, r["at"]
            r["state"] = state
            self.latest = r
            self.history.append({"at": round(r["at"]), "state": state})

    def run(self) -> None:
        while True:
            start = time.monotonic()
            try:
                self.record(self.probe_once())
            except Exception as e:  # noqa: BLE001  (never let one bad round stop the monitor)
                print(f"probe round failed: {type(e).__name__}: {e}", flush=True)
            time.sleep(max(1.0, PROBE_SECONDS - (time.monotonic() - start)))

    # -------- answers
    def status(self) -> dict:
        with self.lock:
            r = dict(self.latest or {})
            return {"state": self.state or "unknown", "since": round(self.since), "at": round(r.get("at", 0)),
                    "fresh": bool(r) and time.time() - r["at"] < PROBE_SECONDS * 3,
                    "router": {"host": r.get("router_host", ""), "ok": r.get("router"),
                               "seconds": r.get("router_seconds")},
                    "targets": r.get("targets", []),
                    "dns": {"ok": r.get("dns"), "seconds": r.get("dns_seconds")},
                    "tunnel": r.get("tunnel"),
                    "public": {"url": PUBLIC_URL if PUBLIC_URL.lower() != "none" else "", "ok": r.get("public"),
                               "seconds": r.get("public_seconds"), "status": r.get("public_status")},
                    "success_ratio": r.get("success_ratio"), "retrans_ratio": r.get("retrans_ratio"),
                    "history": list(self.history)}


def esc(v) -> str:
    return str(v).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def lbl(**kw) -> str:
    return "{" + ",".join(f'{k}="{esc(v)}"' for k, v in kw.items()) + "}"


def render(st: dict) -> str:
    """Prometheus text from a status() answer."""
    rows: dict[str, list[str]] = {k: [] for k in METRICS}

    def add(name: str, value, **labels) -> None:
        if value is None:
            return
        if isinstance(value, bool):
            value = int(value)
        rows[name].append(f"{name}{lbl(**labels) if labels else ''} {value}")

    add("pi_uplink_up", bool(st.get("fresh")))
    if st.get("at"):
        add("pi_uplink_last_probe_timestamp_seconds", st["at"])
        for s in STATES:
            add("pi_uplink_state", int(st.get("state") == s), state=s)
        add("pi_uplink_router_ok", st["router"]["ok"])
        if st["router"]["ok"] is not None:
            add("pi_uplink_probe_ok", st["router"]["ok"], target="router", kind="router")
            add("pi_uplink_probe_seconds", f"{st['router']['seconds'] or 0:.4f}", target="router", kind="router")
        if st["targets"]:
            add("pi_uplink_internet_ok", any(t["ok"] for t in st["targets"]))
        for t in st["targets"]:
            add("pi_uplink_probe_ok", t["ok"], target=t["target"], kind="internet")
            add("pi_uplink_probe_seconds", f"{t['seconds']:.4f}", target=t["target"], kind="internet")
        add("pi_uplink_dns_ok", st["dns"]["ok"])
        if st["dns"]["ok"] is not None:
            add("pi_uplink_probe_seconds", f"{st['dns']['seconds'] or 0:.4f}", target="dns", kind="dns")
        add("pi_uplink_tunnel_connections", st.get("tunnel"))
        add("pi_uplink_public_ok", st["public"]["ok"])
        if st["public"]["ok"] is not None:
            add("pi_uplink_probe_seconds", f"{st['public']['seconds'] or 0:.4f}", target="public", kind="public")
        if st.get("success_ratio") is not None:
            add("pi_uplink_success_ratio", f"{st['success_ratio']:.4f}")
        if st.get("retrans_ratio") is not None:
            add("pi_uplink_tcp_retrans_ratio", f"{st['retrans_ratio']:.5f}")
    out = []
    for name, (typ, help_) in METRICS.items():
        out += [f"# HELP {name} {help_}", f"# TYPE {name} {typ}", *rows[name]]
    return "\n".join(out) + "\n"


MONITOR = Monitor()


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        ctype = "text/plain; version=0.0.4"
        if self.path == "/health":
            body, code = b"ok\n", 200
        elif self.path == "/metrics":
            body, code = render(MONITOR.status()).encode(), 200
        elif self.path == "/status":
            body, code, ctype = json.dumps(MONITOR.status()).encode(), 200, "application/json"
        else:
            body, code = b"see /metrics or /status\n", 404
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


if __name__ == "__main__":
    threading.Thread(target=MONITOR.run, daemon=True).start()
    host, _, port = os.environ.get("LISTEN", "127.0.0.1:9104").rpartition(":")
    ThreadingHTTPServer((host or "127.0.0.1", int(port)), Handler).serve_forever()
