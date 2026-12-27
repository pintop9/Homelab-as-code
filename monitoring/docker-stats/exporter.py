#!/usr/bin/env python3
"""Each container's CPU, memory, network, health and restarts, as Prometheus metrics.

A light stand-in for cAdvisor (which takes 100+ MB on a Pi). Standard library only.
It asks Docker through socket-proxy-ro, which lets through only the three GET requests below
(rules: haproxy.cfg), over a unix socket only the two share, and answers VictoriaMetrics on :9101/metrics. Each scrape asks Docker
afresh (one-shot stats, a few at a time), so nothing runs between scrapes.

  DOCKER_HOST   unix:///docker-ro/docker.sock (default), or tcp://host:port
  LISTEN        address:port to answer on (default 0.0.0.0:9101; compose publishes it on
                the Pi's 127.0.0.1 only)
"""
from __future__ import annotations

import http.client
import json
import os
import re
import socket
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DOCKER = os.environ.get("DOCKER_HOST", "unix:///docker-ro/docker.sock").replace("tcp://", "http://", 1)
TIMEOUT = 10

# name → (type, help). The dashboard test checks every pi_container_* it uses is here.
METRICS = {
    "pi_container_up": ("gauge", "1 if the container is running"),
    "pi_container_health": ("gauge", "1 for the container's current Docker health state"),
    "pi_container_restarts_total": ("counter", "How many times Docker restarted the container"),
    "pi_container_memory_bytes": ("gauge", "Memory in use, without page cache (like docker stats)"),
    "pi_container_memory_limit_bytes": ("gauge", "Memory limit (mem_limit), or the machine's memory"),
    "pi_container_cpu_seconds_total": ("counter", "CPU time used"),
    "pi_container_network_receive_bytes_total": ("counter", "Bytes received (own network only)"),
    "pi_container_network_transmit_bytes_total": ("counter", "Bytes sent (own network only)"),
    "pi_docker_stats_up": ("gauge", "1 if Docker answered through the proxy"),
    "pi_docker_stats_scrape_seconds": ("gauge", "How long the last scrape took"),
}


class UnixConnection(http.client.HTTPConnection):
    """HTTP over a unix socket."""

    def __init__(self, sock_path: str):
        super().__init__("docker", timeout=TIMEOUT)
        self.sock_path = sock_path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.sock_path)


def get(path: str):
    if DOCKER.startswith("unix://"):
        conn = UnixConnection(DOCKER.removeprefix("unix://"))
        try:
            conn.request("GET", path, headers={"Connection": "close"})
            r = conn.getresponse()
            if r.status != 200:
                raise OSError(f"HTTP {r.status} for {path}")
            return json.load(r)
        finally:
            conn.close()
    with urllib.request.urlopen(DOCKER + path, timeout=TIMEOUT) as r:
        return json.load(r)


def health_of(status: str) -> str:
    """docker ps STATUS → healthy / unhealthy / starting / none."""
    m = re.search(r"\((healthy|unhealthy|health: starting)\)", status or "")
    return {"health: starting": "starting"}.get(m.group(1), m.group(1)) if m else "none"


def esc(v: str) -> str:
    return str(v).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def memory_used(mem: dict) -> int:
    """Like `docker stats`: usage minus the reclaimable page cache (cgroup v2 and v1)."""
    usage = mem.get("usage") or 0
    st = mem.get("stats") or {}
    cache = st.get("inactive_file", st.get("total_inactive_file", 0)) or 0
    return max(usage - cache, 0) if cache < usage else usage


def render(containers: list[dict], stats: dict[str, dict], inspects: dict[str, dict], took: float,
           up: bool = True) -> str:
    """Prometheus text format from /containers/json, per-id stats and per-id inspect."""
    rows: dict[str, list[str]] = {k: [] for k in METRICS}
    for c in containers:
        cid = c.get("Id", "")
        name = esc((c.get("Names") or ["/" + cid[:12]])[0].lstrip("/"))
        lbl = f'name="{name}"'
        running = c.get("State") == "running"
        rows["pi_container_up"].append(f"pi_container_up{{{lbl}}} {1 if running else 0}")
        rows["pi_container_health"].append(
            f'pi_container_health{{{lbl},state="{health_of(c.get("Status", ""))}"}} 1')
        rc = (inspects.get(cid) or {}).get("RestartCount")
        if rc is not None:
            rows["pi_container_restarts_total"].append(f"pi_container_restarts_total{{{lbl}}} {rc}")
        s = stats.get(cid)
        if not running or not s:
            continue
        mem = s.get("memory_stats") or {}
        if mem.get("usage") is not None:
            rows["pi_container_memory_bytes"].append(f"pi_container_memory_bytes{{{lbl}}} {memory_used(mem)}")
        if mem.get("limit"):
            rows["pi_container_memory_limit_bytes"].append(f"pi_container_memory_limit_bytes{{{lbl}}} {mem['limit']}")
        cpu = ((s.get("cpu_stats") or {}).get("cpu_usage") or {}).get("total_usage")
        if cpu is not None:
            rows["pi_container_cpu_seconds_total"].append(f"pi_container_cpu_seconds_total{{{lbl}}} {cpu / 1e9:.3f}")
        nets = s.get("networks")
        if nets:    # host-network containers have none: their traffic is the machine's
            rx = sum(n.get("rx_bytes", 0) for n in nets.values())
            tx = sum(n.get("tx_bytes", 0) for n in nets.values())
            rows["pi_container_network_receive_bytes_total"].append(
                f"pi_container_network_receive_bytes_total{{{lbl}}} {rx}")
            rows["pi_container_network_transmit_bytes_total"].append(
                f"pi_container_network_transmit_bytes_total{{{lbl}}} {tx}")
    rows["pi_docker_stats_up"].append(f"pi_docker_stats_up {1 if up else 0}")
    rows["pi_docker_stats_scrape_seconds"].append(f"pi_docker_stats_scrape_seconds {took:.3f}")
    out = []
    for name, (typ, help_) in METRICS.items():
        out += [f"# HELP {name} {help_}", f"# TYPE {name} {typ}", *rows[name]]
    return "\n".join(out) + "\n"


def collect() -> str:
    t0 = time.monotonic()
    try:
        containers = get("/containers/json?all=1")
    except Exception:
        return render([], {}, {}, time.monotonic() - t0, up=False)

    def one(c):
        cid = c["Id"]
        st = None
        try:
            if c.get("State") == "running":
                st = get(f"/containers/{cid}/stats?stream=false&one-shot=true")
            return cid, st, get(f"/containers/{cid}/json")
        except Exception:     # gone between the list and now
            return cid, st, None

    with ThreadPoolExecutor(4) as ex:
        res = list(ex.map(one, containers))
    stats = {cid: s for cid, s, _ in res if s}
    inspects = {cid: i for cid, _, i in res if i}
    return render(containers, stats, inspects, time.monotonic() - t0)


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/health":
            body, code = b"ok\n", 200
        elif self.path == "/metrics":
            body, code = collect().encode(), 200
        else:
            body, code = b"see /metrics\n", 404
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):   # quiet: one line per scrape would fill the log
        pass


if __name__ == "__main__":
    host, _, port = os.environ.get("LISTEN", "0.0.0.0:9101").rpartition(":")
    ThreadingHTTPServer((host or "0.0.0.0", int(port)), Handler).serve_forever()
