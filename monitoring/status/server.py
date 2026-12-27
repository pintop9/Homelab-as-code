#!/usr/bin/env python3
"""A public, read-only status page for the Pi: one page, no login, nothing sensitive.

Serves three addresses and nothing else, GET only:
  /             the page (plain HTML and CSS plus one small script of its own: the Refresh button, and the same
                refresh by itself every minute; without scripts the page reloads itself every minute)
  /status.json  the same figures for tools
  /health       "ok" (the container's healthcheck)

Every figure comes from VictoriaMetrics through a fixed list of queries (QUERIES below): the page takes no
input, so a visitor can't ask for anything else. Answers are kept for CACHE_SECONDS, so however often
the page is loaded or Refresh is pressed, by however many visitors, VictoriaMetrics is asked at most that
often. Refresh only loads "/" again: the server can't tell it from any other visit, and it starts nothing on the Pi.

What is left out on purpose: addresses and host names, file paths, runner and machine names (runners are
shown per group), the names of the apps in STATUS_HIDE (counted as "other apps"), and anything about
what is in the libraries. Meant to sit behind a Cloudflare Tunnel rule for "/" and "/status.json" on
dashboard.<domain>; it listens on localhost only.

Settings (environment): LISTEN (127.0.0.1:9105), VM_URL (http://127.0.0.1:8428), STATUS_TITLE,
STATUS_HIDE (comma-separated app names counted as "other apps"), STATUS_IGNORE (apps left out: ones that
run once and stop), CACHE_SECONDS (10, at least 5)."""
from __future__ import annotations

import base64
import hashlib
import html
import json
import os
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from zoneinfo import ZoneInfo

LISTEN = os.environ.get("LISTEN", "127.0.0.1:9105")
VM_URL = os.environ.get("VM_URL", "http://127.0.0.1:8428").rstrip("/")
TITLE = os.environ.get("STATUS_TITLE", "Pi status")
HIDE = {x.strip() for x in os.environ.get(
    "STATUS_HIDE", "gluetun,qbittorrent,jackett,flaresolverr,sonarr,radarr,bazarr,prowlarr").split(",") if x.strip()}
IGNORE = {x.strip() for x in os.environ.get("STATUS_IGNORE", "kometa").split(",") if x.strip()}
CACHE_SECONDS = max(5, int(os.environ.get("CACHE_SECONDS", "10")))
ZONE = ZoneInfo("Europe/Berlin")   # the page's clock, whatever the visitor's is; summer time comes from the zone data
ASK_SECONDS = 8              # all the queries together; the page's script waits longer than this
STALE_SECONDS = 180          # older than this and the page says so instead of showing old figures as current

NET = 'device!~"lo|veth.*|br-.*|docker.*|tun.*|wg.*"'
FS = 'fstype!~"tmpfs|overlay|squashfs|ramfs|devtmpfs|vfat"'
QUERIES = {
    "age": "time() - max(timestamp(node_load1))",
    "uptime": "max(node_time_seconds - node_boot_time_seconds)",
    "cpu": '100 * (1 - avg(rate(node_cpu_seconds_total{mode="idle"}[5m])))',
    "cores": "count(count by (cpu) (node_cpu_seconds_total))",
    "load": "max(node_load1)",
    "memory": "100 * (1 - max(node_memory_MemAvailable_bytes) / max(node_memory_MemTotal_bytes))",
    "temp": "max(node_thermal_zone_temp)",
    "net_down": f"8 * sum(rate(node_network_receive_bytes_total{{{NET}}}[5m]))",
    "net_up": f"8 * sum(rate(node_network_transmit_bytes_total{{{NET}}}[5m]))",
    "disk_size": f"max by (mountpoint) (node_filesystem_size_bytes{{{FS}}})",
    "disk_free": f"max by (mountpoint) (node_filesystem_avail_bytes{{{FS}}})",
    "uplink": "max by (state) (pi_uplink_state) == 1",
    "uplink_ok": "max(pi_uplink_success_ratio)",
    "app_up": "max by (name) (pi_container_up)",
    "app_health": "max by (name, state) (pi_container_health) == 1",
    "runner_online": "sum by (labels) (pi_ci_runner_online * on (runner) group_left (labels) pi_ci_runner_info)",
    "runner_busy": "sum by (labels) (pi_ci_runner_busy * on (runner) group_left (labels) pi_ci_runner_info)",
    "runner_total": "count by (labels) (pi_ci_runner_info)",
    "jobs_waiting": "sum(pi_ci_jobs_waiting)",
    "job_wait": "max(pi_ci_job_wait_oldest_seconds)",
    "deploy": 'max(pi_deploy_last_timestamp_seconds{result="ok"})',
}


def ask(query: str, timeout: float = ASK_SECONDS) -> list[tuple[dict, float]]:
    """One instant query: [(labels, value), ...]. Raises on any failure.
    nocache=1: without it VictoriaMetrics answers as of 30 seconds ago (its -search.latencyOffset)."""
    url = f"{VM_URL}/api/v1/query?" + urllib.parse.urlencode({"query": query, "nocache": 1})
    with urllib.request.urlopen(url, timeout=timeout) as r:
        data = json.load(r)
    return [(s.get("metric", {}), float(s["value"][1])) for s in data["data"]["result"]]


def one(rows) -> float | None:
    return rows[0][1] if rows else None


def disk_name(mount: str) -> str | None:
    """The public name of a mount: no paths. None for mounts that aren't shown."""
    if mount == "/":
        return "System"
    parts = mount.strip("/").split("/")
    if len(parts) == 2 and parts[0] == "mnt":
        return parts[1].replace("_", " ")
    if len(parts) == 2 and parts[0] == "storage":
        return f"Pool: {parts[1]}"
    return None


def level(value: float | None, warn: float, crit: float) -> str:
    if value is None:
        return "unknown"
    return "critical" if value >= crit else "warning" if value >= warn else "good"


def build(raw: dict[str, list], now: float) -> dict:
    """The page's figures from the queries' answers. Pure: no network, no clock."""
    age = one(raw.get("age", []))
    fresh = age is not None and age <= STALE_SECONDS
    out: dict = {"title": TITLE, "generated": int(now), "fresh": fresh}
    if not fresh:
        out["state"] = "unknown"
        out["summary"] = "No fresh data from the Pi" + ("" if age is None else f" (last seen {span(age)} ago)")
        return out

    cores = one(raw.get("cores", [])) or 1
    load = one(raw.get("load", []))
    out["pi"] = {
        "uptime_seconds": one(raw.get("uptime", [])),
        "cpu_percent": one(raw.get("cpu", [])), "cores": int(cores), "load": load,
        "memory_percent": one(raw.get("memory", [])), "temperature_c": one(raw.get("temp", [])),
        "network_down_bps": one(raw.get("net_down", [])), "network_up_bps": one(raw.get("net_up", [])),
    }
    problems: list[str] = []
    temp = level(out["pi"]["temperature_c"], 75, 82)
    mem = level(out["pi"]["memory_percent"], 90, 97)
    out["pi"]["temperature_state"], out["pi"]["memory_state"] = temp, mem
    if temp in ("warning", "critical"):
        problems.append("the Pi is running hot")
    if mem in ("warning", "critical"):
        problems.append("memory is nearly full")

    free = {m.get("mountpoint", ""): v for m, v in raw.get("disk_free", [])}
    disks = []
    for m, size in raw.get("disk_size", []):
        mount = m.get("mountpoint", "")
        name = disk_name(mount)
        if not name or size <= 0 or mount not in free:
            continue
        used = 100 * (1 - free[mount] / size)
        disks.append({"name": name, "used_percent": used, "size_bytes": size, "free_bytes": free[mount],
                      "state": level(used, 90, 97)})
    out["disks"] = sorted(disks, key=lambda d: (not d["name"].startswith("Pool"), d["name"] != "System", d["name"].lower()))
    full = [d["name"] for d in disks if d["state"] in ("warning", "critical")]
    if full:
        problems.append(f"{len(full)} disk{'s' if len(full) > 1 else ''} nearly full")

    state = next((m.get("state", "") for m, _ in raw.get("uplink", [])), "")
    out["internet"] = {"state": state or "unknown", "probe_success_ratio": one(raw.get("uplink_ok", []))}
    if state and state != "ok":
        problems.append("the internet connection has trouble")

    health = {m.get("name", ""): m.get("state", "") for m, _ in raw.get("app_health", [])}
    apps, other_total, other_ok = [], 0, 0
    for m, up in sorted(raw.get("app_up", []), key=lambda r: r[0].get("name", "")):
        name = m.get("name", "")
        if not name or name in IGNORE:
            continue
        # Not running reads as "stopped", not as a fault: an app that crashes is started again by Docker and
        # shows as unhealthy or starting; one that stays down was stopped by hand.
        st = "stopped" if up < 1 else "unhealthy" if health.get(name) == "unhealthy" else \
             "starting" if health.get(name) == "starting" else "running"
        if name in HIDE:
            if st == "stopped":
                continue
            other_total += 1
            other_ok += st == "running"
        else:
            apps.append({"name": name, "state": st})
    out["apps"] = apps
    out["other_apps"] = {"total": other_total, "running": other_ok}
    bad = sum(a["state"] == "unhealthy" for a in apps) + (other_total - other_ok)
    if bad:
        problems.append(f"{bad} app{'s' if bad > 1 else ''} not running well")

    total = {m.get("labels", ""): v for m, v in raw.get("runner_total", [])}
    online = {m.get("labels", ""): v for m, v in raw.get("runner_online", [])}
    busy = {m.get("labels", ""): v for m, v in raw.get("runner_busy", [])}
    out["runners"] = [{"group": g, "total": int(n), "online": int(online.get(g, 0)), "busy": int(busy.get(g, 0))}
                      for g, n in sorted(total.items()) if g]
    out["ci"] = {"jobs_waiting": int(one(raw.get("jobs_waiting", [])) or 0),
                 "oldest_wait_seconds": one(raw.get("job_wait", [])) or 0}
    out["last_deploy"] = one(raw.get("deploy", []))

    worst = "critical" if (state and state not in ("ok", "degraded")) or "critical" in (temp, mem) or \
        any(d["state"] == "critical" for d in disks) else "warning" if problems else "good"
    out["state"] = worst
    out["problems"] = problems
    out["summary"] = "All systems normal" if not problems else problems[0][0].upper() + problems[0][1:] + (
        f", and {len(problems) - 1} more" if len(problems) > 1 else "")
    return out


class Cache:
    def __init__(self):
        self.lock, self.at, self.data = threading.Lock(), 0.0, None

    def get(self) -> dict:
        with self.lock:
            now = time.time()
            if self.data is None or now - self.at >= CACHE_SECONDS:
                raw, end = {}, time.monotonic() + ASK_SECONDS
                try:
                    for key, query in QUERIES.items():
                        raw[key] = ask(query, timeout=max(0.1, end - time.monotonic()))
                except Exception:                 # VictoriaMetrics is down or slow: say "no data", never an error page
                    raw = {}
                self.data, self.at = build(raw, now), time.time()   # kept from when the answers are in
            return self.data


# ---------------------------------------------------------------- the page

def span(seconds: float) -> str:
    s = int(seconds)
    if s >= 2 * 86400:
        return f"{s // 86400} days"
    if s >= 3600:
        return f"{s // 3600} h {s % 3600 // 60} min"
    if s >= 60:
        return f"{s // 60} min"
    return f"{s} s"


def clock(ts: float) -> str:
    return f"{datetime.fromtimestamp(ts, ZONE):%d %b %Y, %H:%M:%S} Germany time"


def size(b: float) -> str:
    for unit, n in (("TB", 1e12), ("GB", 1e9), ("MB", 1e6)):
        if b >= n:
            return f"{b / n:.1f} {unit}" if b / n < 100 else f"{b / n:.0f} {unit}"
    return f"{b:.0f} B"


def speed(bps: float | None) -> str:
    if bps is None:
        return "–"
    for unit, n in (("Gbit/s", 1e9), ("Mbit/s", 1e6), ("kbit/s", 1e3)):
        if bps >= n:
            return f"{bps / n:.1f} {unit}"
    return f"{bps:.0f} bit/s"


def num(v: float | None, unit: str = "", digits: int = 0) -> str:
    return "–" if v is None else f"{v:.{digits}f}{unit}"


ICON = {"good": "✓", "running": "✓", "ok": "✓", "warning": "!", "degraded": "!", "starting": "…",
        "critical": "✕", "unhealthy": "✕", "unknown": "?", "stopped": "–", "offline": "–"}
TONE = {"running": "good", "ok": "good", "degraded": "warning", "starting": "warning", "unhealthy": "critical"}
INTERNET = {"ok": "Online", "degraded": "Online, slower than usual", "router": "Router not answering",
            "internet": "Internet down", "dns": "Name lookups failing", "tunnel": "Remote access down",
            "public": "Remote access not answering", "unknown": "Unknown"}

CSS = """
:root{--surface:#fff;--page:#f6f6f6;--ink:#191919;--ink2:#666;--line:#e7e7e7;--track:#ececec;--fill:#3b82c4;
--good:#0aac23;--warning:#fbb315;--critical:#dc3c3d;--unknown:#8a8a8a}
@media (prefers-color-scheme:dark){:root{--surface:#191919;--page:#101010;--ink:#efefef;--ink2:#9c9c9c;--line:#303030;
--track:#2a2a2a;--fill:#5a9bd8;--unknown:#777}}
*{box-sizing:border-box}body{margin:0;background:var(--page);color:var(--ink);
font:16px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
main{max-width:980px;margin:0 auto;padding:24px 16px 48px}
h1{font-size:15px;font-weight:600;margin:0;color:var(--ink2);letter-spacing:.02em}
.top{display:flex;align-items:center;justify-content:space-between;gap:12px;min-height:44px}
button{flex:none;display:inline-flex;align-items:center;justify-content:center;gap:8px;min-height:44px;min-width:138px;padding:0 16px;
font:inherit;font-size:15px;font-weight:600;color:var(--ink);background:var(--surface);border:1px solid var(--line);
border-radius:10px;cursor:pointer;touch-action:manipulation}
button[hidden]{display:none}button:hover{border-color:var(--ink2)}button:focus-visible{outline:3px solid var(--fill);outline-offset:2px}
button svg{width:17px;height:17px;fill:none;stroke:currentColor;stroke-width:2.2;stroke-linecap:round;stroke-linejoin:round}
button[aria-disabled=true]{color:var(--ink2);cursor:default}
@media (prefers-reduced-motion:no-preference){button[aria-disabled=true] svg{animation:turn .8s linear infinite}}
@keyframes turn{to{transform:rotate(360deg)}}
#msg{margin:4px 0 0;min-height:21px;font-size:14px;color:var(--ink2)}#msg.bad{color:var(--ink);font-weight:600}
h2{font-size:13px;font-weight:600;color:var(--ink2);text-transform:uppercase;letter-spacing:.06em;margin:28px 0 10px}
nav{position:sticky;top:0;z-index:2;display:flex;gap:4px;margin:14px -16px 0;padding:0 8px;overflow-x:auto;scrollbar-width:none;
background:var(--page);border-bottom:1px solid var(--line)}nav[hidden]{display:none}nav::-webkit-scrollbar{display:none}
nav a{flex:none;display:flex;align-items:center;gap:6px;min-height:48px;padding:0 9px;color:var(--ink2);font-size:15px;font-weight:600;
text-decoration:none;border-bottom:3px solid transparent;touch-action:manipulation}nav a:hover{color:var(--ink)}
nav a[aria-current]{color:var(--ink);border-bottom-color:var(--fill)}nav a:focus-visible{outline:3px solid var(--fill);outline-offset:-3px}
nav .dot{width:16px;height:16px;font-size:11px}h2{scroll-margin-top:64px}
.sr{position:absolute;width:1px;height:1px;overflow:hidden;clip-path:inset(50%);white-space:nowrap}
@media (prefers-reduced-motion:no-preference){html{scroll-behavior:smooth}}
.hero{display:flex;align-items:center;gap:14px;margin:10px 0 6px}
.hero .big{font-size:34px;font-weight:650;line-height:1.15}
.dot{flex:none;display:inline-grid;place-items:center;width:22px;height:22px;border-radius:50%;color:#fff;
font-size:13px;font-weight:700;line-height:1}
.hero .dot{width:38px;height:38px;font-size:22px}
.good{background:var(--good)}.warning{background:var(--warning);color:#0b0b0b}.critical{background:var(--critical)}
.unknown{background:var(--unknown)}
.sub{color:var(--ink2);font-size:14px}
.card{background:var(--surface);border:1px solid var(--line);border-radius:10px}
.tiles{display:grid;grid-template-columns:repeat(3,1fr);gap:10px}
.tile{padding:14px 16px}.tile .k{color:var(--ink2);font-size:13px}
.tile .v{font-size:26px;font-weight:650;margin-top:2px;white-space:nowrap}
.tile .n{color:var(--ink2);font-size:13px}
.rows{padding:4px 16px}.row{display:grid;grid-template-columns:minmax(110px,190px) 1fr auto;gap:14px;align-items:center;
padding:10px 0;border-top:1px solid var(--line)}.row:first-child{border-top:0}
.meter{height:8px;background:var(--track);border-radius:4px;overflow:hidden}
.meter i{display:block;height:100%;background:var(--fill);border-radius:4px}
.meter i.warning{background:var(--warning)}.meter i.critical{background:var(--critical)}
.val{font-variant-numeric:tabular-nums;font-size:14px;color:var(--ink2);white-space:nowrap;text-align:right;min-width:250px}
.val b{color:var(--ink);font-weight:600}
.apps{display:grid;grid-template-columns:repeat(auto-fill,minmax(180px,1fr));gap:8px}
.app{display:flex;align-items:center;gap:10px;padding:10px 12px}.app .s{color:var(--ink2);font-size:13px}
.app>div{min-width:0;overflow-wrap:anywhere}
table{width:100%;border-collapse:collapse;font-size:15px}th,td{text-align:left;padding:10px 16px;border-top:1px solid var(--line)}
th{font-size:13px;color:var(--ink2);font-weight:600;border-top:0}td.r,th.r{text-align:right;font-variant-numeric:tabular-nums}
footer{margin-top:28px;color:var(--ink2);font-size:13px}
@media (max-width:620px){.tiles{grid-template-columns:repeat(2,1fr)}.tile .v{font-size:22px}
.row{grid-template-columns:1fr auto}.row .meter{grid-column:1/-1;order:3}.val{min-width:0}.hero .big{font-size:26px}}
"""

# The page's only script: the Refresh button, and the same refresh by itself every minute. It loads "/" again and
# swaps the new figures in. When there is no answer, or no fresh figures, the last ones stay and the page says so.
# It also marks the section on the screen in the menu that stays at the top; the menu's links work without it.
# HEADERS allows this exact text and no other script (its hash); keep it free of anything that comes from data.
SCRIPT = """
(function () {
  "use strict";
  var EVERY = 60000, WAIT = 20000;
  var $ = function (id) { return document.getElementById(id); };
  var button = $("refresh"), label = button.querySelector("span"), busy = false, tapped = false, last = Date.now();
  var picked = null;                                 // the section just chosen in the menu, until the visitor scrolls

  function here() {
    var links = [].slice.call(document.querySelectorAll("#nav a")), now = links[0];
    if (!now) return;
    var line = $("nav").getBoundingClientRect().bottom + 40;
    links.forEach(function (a) { if ($(a.hash.slice(1)).getBoundingClientRect().top <= line) now = a; });
    if (scrollY > 0 && innerHeight + scrollY >= document.documentElement.scrollHeight - 2) now = links[links.length - 1];
    links.forEach(function (a) { if (a.hash === picked) now = a; });   // a short last section can't reach the top
    if (now.hasAttribute("aria-current")) return;
    links.forEach(function (a) { a.removeAttribute("aria-current"); });
    now.setAttribute("aria-current", "true");
    $("nav").scrollLeft = now.offsetLeft - ($("nav").clientWidth - now.offsetWidth) / 2;
  }
  function free() { picked = null; }

  function say(text, bad) {
    var m = $("msg");
    if (m.textContent !== text) m.textContent = text;
    m.className = bad ? "bad" : "";
  }
  function kept() {                                  // what is said about figures that stay on the page
    return $("figures").children.length ? " These are the last numbers, from " + $("figures").dataset.at + "." : "";
  }
  function unreachable() {
    var mark = document.querySelector(".hero .dot");
    mark.className = "dot unknown";
    mark.textContent = "?";
    document.querySelector(".hero .big").textContent = "Can't reach the Pi";
    say((navigator.onLine === false ? "You seem to be offline." : "Check your connection, or try again in a minute.") + kept(), true);
  }
  function show(text) {
    var doc = new DOMParser().parseFromString(text, "text/html"), page = doc.querySelector("main[data-version]");
    if (!page) throw new Error("not the status page");
    if (page.dataset.version !== document.querySelector("main").dataset.version) return location.reload();
    var fresh = doc.getElementById("figures");
    $("head").replaceWith(doc.getElementById("head"));
    if (fresh.children.length) {
      $("figures").replaceWith(fresh);
      var menu = doc.getElementById("nav");
      if (menu.dataset.shows !== $("nav").dataset.shows) $("nav").replaceWith(menu);
      here();
      say(tapped ? "Up to date." : "", false);
    } else {
      say("The Pi answered, but has no new readings." + kept(), true);
    }
  }
  function refresh() {
    if (busy) return;                                // a press while the page refreshes itself shows that refresh
    busy = true;
    last = Date.now();
    var stop = new AbortController(), timer = setTimeout(function () { stop.abort(); }, WAIT);
    fetch("/", { cache: "no-store", credentials: "same-origin", signal: stop.signal }).then(function (r) {
      if (!r.ok) throw new Error("answered " + r.status);
      return r.text();
    }).then(show).catch(unreachable).then(function () {
      clearTimeout(timer);
      busy = tapped = false;
      button.removeAttribute("aria-disabled");
      label.textContent = "Refresh";
    });
  }
  function due() { if (!document.hidden && Date.now() - last >= EVERY) refresh(); }

  button.addEventListener("click", function () {
    if (tapped) return;
    tapped = true;
    button.setAttribute("aria-disabled", "true");
    label.textContent = "Refreshing\u2026";
    say("", false);
    refresh();
  });
  ["wheel", "pointerdown", "keydown"].forEach(function (e) { document.addEventListener(e, free, { passive: true }); });
  document.addEventListener("click", function (e) {
    var a = e.target.closest("#nav a");
    if (a) { picked = a.hash; here(); }
  });
  document.addEventListener("scroll", here, { passive: true });
  addEventListener("resize", here);
  here();
  document.addEventListener("visibilitychange", due);  // back on the tab after a while: new figures at once
  setInterval(due, 1000);
  button.hidden = false;
})();
"""
SCRIPT_HASH = "sha256-" + base64.b64encode(hashlib.sha256(SCRIPT.encode()).digest()).decode()
VERSION = hashlib.sha256((CSS + SCRIPT).encode()).hexdigest()[:12]   # an open page loads itself anew when this changes
BUTTON = ('<button id="refresh" type="button" hidden><svg viewBox="0 0 24 24" aria-hidden="true">'
          '<path d="M20 11a8 8 0 1 0-.7 4.5M20 5.2V11h-5.8"/></svg><span>Refresh</span></button>')


def esc(v) -> str:
    return html.escape(str(v), quote=True)


def dot(state: str, big: bool = False) -> str:
    tone = TONE.get(state, state if state in ("good", "warning", "critical") else "unknown")
    return f'<span class="dot {tone}" aria-hidden="true">{ICON.get(state, "?")}</span>'


def section(key: str, title: str) -> str:
    return f'<h2 id="s-{key}">{title}</h2>'


def menu(sections: list[tuple[str, str, str]]) -> str:
    """The menu that stays at the top: a link per section on the page, with a mark on one that has trouble."""
    links = "".join(f'<a href="#s-{key}">{label}' + (f'{dot(tone)}<span class="sr">, has a problem</span>' if tone else "") + "</a>"
                    for key, label, tone in sections)
    shows = " ".join(f"{key}:{tone}" for key, _, tone in sections)     # the script swaps the menu only when this changes
    return f'<nav id="nav" aria-label="Sections" data-shows="{shows}"{"" if sections else " hidden"}>{links}</nav>'


def worst(states) -> str:
    """"critical", "warning" or "" (nothing to mark) for a section."""
    tones = {TONE.get(s, s) for s in states}
    return next((t for t in ("critical", "warning") if t in tones), "")


def page(d: dict) -> str:
    head = (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><title>{esc(d["title"])}</title>'
            '<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex,nofollow">'
            f'<noscript><meta http-equiv="refresh" content="60"></noscript><style>{CSS}</style></head>'
            f'<body><main data-version="{VERSION}">')
    tail = f'</div></main><script data-cfasync="false">{SCRIPT}</script></body></html>'   # cfasync: Cloudflare leaves it as it is
    out = [head, f'<div class="top"><h1>{esc(d["title"])}</h1>{BUTTON}</div><div id="head">',
           f'<div class="hero">{dot(d["state"])}<div class="big">{esc(d["summary"])}</div></div>',
           f'<div class="sub">Updated {esc(clock(d["generated"]))}. This page refreshes itself every minute.</div></div>',
           '<p id="msg" role="status"></p>']
    figures = f'<div id="figures" data-at="{esc(clock(d["generated"]))}">'
    if not d["fresh"]:
        return "".join(out) + menu([]) + figures + tail

    p, net, o = d["pi"], d["internet"], d["other_apps"]
    net_dot = net["state"] if net["state"] in ("ok", "degraded", "unknown") else "critical"
    sections = [("pi", "The Pi", worst([p["temperature_state"], p["memory_state"]])), ("internet", "Internet", worst([net_dot]))]
    if d["disks"]:
        sections.append(("disks", "Disks", worst(k["state"] for k in d["disks"])))
    if d["apps"] or o["total"]:
        sections.append(("apps", "Apps", worst([a["state"] for a in d["apps"] if a["state"] == "unhealthy"]
                                               + ["unhealthy"] * (o["running"] < o["total"]))))
    if d["runners"]:
        sections.append(("runners", "Runners", ""))
    out += [menu(sections), figures]
    tiles = [("CPU", num(p["cpu_percent"], "%"), f'{p["cores"]} cores, load {num(p["load"], digits=1)}'),
             ("Memory", num(p["memory_percent"], "%"), "in use"),
             ("Temperature", num(p["temperature_c"], " °C"), {"good": "normal", "warning": "warm", "critical": "too hot"}.get(p["temperature_state"], "")),
             ("Download", speed(p["network_down_bps"]), "last 5 minutes"),
             ("Upload", speed(p["network_up_bps"]), "last 5 minutes"),
             ("Running for", span(p["uptime_seconds"]) if p["uptime_seconds"] is not None else "–", "since the last restart")]
    out.append(section("pi", "The Pi") + '<div class="tiles">' + "".join(
        f'<div class="card tile"><div class="k">{esc(k)}</div><div class="v">{esc(v)}</div><div class="n">{esc(n)}</div></div>'
        for k, v, n in tiles) + "</div>")

    ratio = net["probe_success_ratio"]
    out.append(section("internet", "Internet") + '<div class="card rows"><div class="row">'
               f'<div style="display:flex;gap:10px;align-items:center">{dot(net_dot)}'
               f'<b>{esc(INTERNET.get(net["state"], "Trouble"))}</b></div><div></div>'
               f'<div class="val">{"" if ratio is None else "<b>" + esc(f"{ratio * 100:.0f}%") + "</b> of checks answered"}</div></div></div>')

    if d["disks"]:
        rows = []
        for k in d["disks"]:
            cls = "" if k["state"] == "good" else f' class="{k["state"]}"'
            note = "" if k["state"] == "good" else f' {dot(k["state"])}'
            rows.append(f'<div class="row"><div><b>{esc(k["name"])}</b>{note}</div>'
                        f'<div class="meter" role="img" aria-label="{k["used_percent"]:.0f}% used"><i{cls} style="width:{min(100, max(0, k["used_percent"])):.1f}%"></i></div>'
                        f'<div class="val"><b>{k["used_percent"]:.0f}%</b> used · {esc(size(k["free_bytes"]))} free of {esc(size(k["size_bytes"]))}</div></div>')
        out.append(section("disks", "Disks") + '<div class="card rows">' + "".join(rows) + "</div>")

    cards = [f'<div class="card app">{dot(a["state"])}<div><div><b>{esc(a["name"])}</b></div><div class="s">{esc(a["state"])}</div></div></div>'
             for a in d["apps"]]
    if o["total"]:
        st = "running" if o["running"] == o["total"] else "unhealthy"
        cards.append(f'<div class="card app">{dot(st)}<div><div><b>Other apps</b></div><div class="s">{o["running"]} of {o["total"]} running</div></div></div>')
    if cards:
        out.append(section("apps", "Apps") + '<div class="apps">' + "".join(cards) + "</div>")

    if d["runners"]:
        body = "".join(f'<tr><td>{dot("good" if r["online"] else "offline")} &nbsp;{esc(r["group"])}</td>'
                       f'<td class="r">{r["online"]} of {r["total"]}</td><td class="r">{r["busy"]}</td></tr>' for r in d["runners"])
        ci = d["ci"]
        wait = f'{ci["jobs_waiting"]} job{"" if ci["jobs_waiting"] == 1 else "s"} waiting' + (
            f', the oldest for {span(ci["oldest_wait_seconds"])}' if ci["jobs_waiting"] else "")
        out.append(section("runners", "Build runners") + '<div class="card"><table><thead><tr><th>Group</th><th class="r">Online</th>'
                   f'<th class="r">Busy now</th></tr></thead><tbody>{body}</tbody></table></div><div class="sub" style="margin-top:8px">{esc(wait)}.</div>')

    foot = "" if not d.get("last_deploy") else f'Last update of the Pi\'s software: {esc(span(max(0, d["generated"] - d["last_deploy"])))} ago. '
    out.append(f'<footer>{foot}Figures only: no addresses, names of machines or library contents are shown here.</footer>')
    return "".join(out) + tail


HEADERS = {
    "Content-Security-Policy": f"default-src 'none'; style-src 'unsafe-inline'; script-src '{SCRIPT_HASH}'; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer",
    "X-Robots-Tag": "noindex, nofollow",
}
CACHE = Cache()


class Handler(BaseHTTPRequestHandler):
    server_version = "status"
    sys_version = ""

    def reply(self, *args):
        try:
            self._reply(*args)
        except ConnectionError:                      # the visitor hung up before the page was sent
            self.close_connection = True

    def _reply(self, code: int, kind: str, body: bytes, cache: str = "no-store"):
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        for k, v in HEADERS.items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?", 1)[0]          # a query string is ignored, never read
        if path == "/health":
            return self.reply(200, "text/plain; charset=utf-8", b"ok\n")
        if path == "/":
            return self.reply(200, "text/html; charset=utf-8", page(CACHE.get()).encode())
        if path == "/status.json":
            return self.reply(200, "application/json", json.dumps(CACHE.get()).encode())
        self.reply(404, "text/plain; charset=utf-8", b"not found\n")

    do_HEAD = do_GET

    def refuse(self):
        self.reply(405, "text/plain; charset=utf-8", b"read only\n")

    do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = refuse

    def log_message(self, *args):                    # no visitor addresses in the log
        pass


def main():
    host, port = LISTEN.rsplit(":", 1)
    print(f"status page on http://{host}:{port}/ (figures from {VM_URL}, kept {CACHE_SECONDS}s)", flush=True)
    ThreadingHTTPServer((host, int(port)), Handler).serve_forever()


if __name__ == "__main__":
    main()
