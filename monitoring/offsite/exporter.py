#!/usr/bin/env python3
"""Offsite box sync state as Prometheus metrics for the Offsite box Grafana dashboard.

Reads ~/.local/state/offsite-sync/state.json (the sync script writes it after every
torrent copy, clean-up and quota check). No network calls: a scrape just reads the file.
Standard library only.

  STATE_FILE   path to state.json (default /run/offsite/state.json; compose mounts it there)
  LISTEN       address:port (default 0.0.0.0:9103; compose publishes it on 127.0.0.1 only)
"""
from __future__ import annotations

import json
import os
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

STATE_FILE = os.environ.get("STATE_FILE", "/run/offsite/state.json")

# name → (type, help). The dashboard test checks every pi_offsite_* it uses is here.
METRICS = {
    "pi_offsite_up":                    ("gauge",   "1 if state.json was read successfully"),
    "pi_offsite_state_age_seconds":     ("gauge",   "How long ago state.json was last modified"),
    "pi_offsite_synced_total":          ("gauge",   "Torrents in the synced state (not yet deleted from offsite box)"),
    "pi_offsite_synced_bytes_total":    ("gauge",   "Total bytes of synced torrents on the Pi"),
    "pi_offsite_last_sync_timestamp_seconds": ("gauge", "When the most recent torrent was synced (unix timestamp)"),
    "pi_offsite_synced_by_category":    ("gauge",   "Synced torrent count by offsite box category"),
    "pi_offsite_deleted_total":         ("gauge",   "Torrents deleted from the offsite box (still tracked in state)"),
    "pi_offsite_error":                 ("gauge",   "1 if the last sync run ended with an error"),
    "pi_offsite_error_age_seconds":     ("gauge",   "How long ago the current error first appeared"),
    "pi_offsite_disk_used_bytes":       ("gauge",   "Offsite box disk used (from last du, cached 1h)"),
    "pi_offsite_disk_used_pct":         ("gauge",   "Offsite box disk used as percent of quota"),
    "pi_offsite_last_copy_seconds":     ("gauge",   "How long the most recent successful copy took (seconds)"),
    "pi_offsite_avg_copy_seconds":      ("gauge",   "Average copy duration across all synced torrents with timing data"),
    "pi_offsite_total_copy_seconds":    ("gauge",   "Total time spent copying torrents (sum of copy_seconds)"),
}


def esc(v) -> str:
    return str(v).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def lbl(**kw) -> str:
    return "{" + ",".join(f'{k}="{esc(v)}"' for k, v in kw.items()) + "}"


def _num(r: dict, key: str) -> float:
    """A number field of a state.json entry, 0 when it's missing or not a number."""
    try:
        return float(r.get(key) or 0)
    except (TypeError, ValueError):
        return 0.0


def _at(r: dict) -> float:
    """When a copy finished (state.json's "at"), 0 when it's missing or not a number."""
    return _num(r, "at")


def render(state_file: str) -> str:
    rows: dict[str, list[str]] = {k: [] for k in METRICS}

    def add(name: str, value, **labels):
        rows[name].append(f"{name}{lbl(**labels) if labels else ''} {value}")

    try:
        with open(state_file, encoding="utf-8") as fh:
            st = json.load(fh)
        age = time.time() - os.path.getmtime(state_file)
        add("pi_offsite_up", 1)
        add("pi_offsite_state_age_seconds", f"{age:.0f}")
    except (OSError, ValueError):
        add("pi_offsite_up", 0)
        out = []
        for name, (typ, help_) in METRICS.items():
            out += [f"# HELP {name} {help_}", f"# TYPE {name} {typ}", *rows[name]]
        return "\n".join(out) + "\n"

    synced = st.get("synced") or {}
    # Only torrents not yet deleted from the offsite box
    active = {h: r for h, r in synced.items() if not r.get("deleted_on_offsite")}
    deleted = {h: r for h, r in synced.items() if r.get("deleted_on_offsite")}

    add("pi_offsite_synced_total", len(active))
    add("pi_offsite_deleted_total", len(deleted))

    total_bytes = sum(int(r.get("size") or 0) for r in active.values())
    add("pi_offsite_synced_bytes_total", total_bytes)

    # Most recent sync timestamp
    timestamps = [_at(r) for r in active.values() if _at(r)]
    if timestamps:
        add("pi_offsite_last_sync_timestamp_seconds", f"{max(timestamps):.0f}")

    # Count by category
    by_cat: dict[str, int] = {}
    for r in active.values():
        cat = (r.get("category") or "unknown").strip() or "unknown"
        by_cat[cat] = by_cat.get(cat, 0) + 1
    for cat, count in sorted(by_cat.items()):
        add("pi_offsite_synced_by_category", count, category=cat)

    # Copy timing metrics
    # oldest copy first, so timed[-1] is the most recent one (state.json's order is when each was first seen)
    timed = [_num(r, "copy_seconds") for r in sorted(active.values(), key=_at)
             if _num(r, "copy_seconds") > 0]
    if timed:
        add("pi_offsite_last_copy_seconds", f"{timed[-1]:.1f}")
        add("pi_offsite_avg_copy_seconds", f"{sum(timed) / len(timed):.1f}")
        add("pi_offsite_total_copy_seconds", f"{sum(timed):.1f}")

    # Error state
    err = st.get("error")
    if err and isinstance(err, dict):
        add("pi_offsite_error", 1)
        err_age = time.time() - float(err.get("at") or time.time())
        add("pi_offsite_error_age_seconds", f"{err_age:.0f}")
    else:
        add("pi_offsite_error", 0)

    # Disk usage
    usage = st.get("usage")
    if usage and isinstance(usage, dict) and usage.get("used"):
        add("pi_offsite_disk_used_bytes", int(usage["used"]))

    # Quota percent: written by quota_check into state via offsite_used_pct
    # We reconstruct it here if usage is available; quota_gb comes from env
    quota_gb_str = os.environ.get("OFFSITE_QUOTA_GB", "0")
    try:
        quota_gb = float(quota_gb_str)
    except ValueError:
        quota_gb = 0.0
    if quota_gb > 0 and usage and usage.get("used"):
        pct = int(usage["used"]) * 100.0 / (quota_gb * 1e9)
        add("pi_offsite_disk_used_pct", f"{pct:.1f}")

    out = []
    for name, (typ, help_) in METRICS.items():
        out += [f"# HELP {name} {help_}", f"# TYPE {name} {typ}", *rows[name]]
    return "\n".join(out) + "\n"


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/health":
            body, code = b"ok\n", 200
        elif self.path == "/metrics":
            body, code = render(STATE_FILE).encode(), 200
        else:
            body, code = b"see /metrics\n", 404
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


if __name__ == "__main__":
    host, _, port = os.environ.get("LISTEN", "0.0.0.0:9103").rpartition(":")
    ThreadingHTTPServer((host or "0.0.0.0", int(port)), Handler).serve_forever()
