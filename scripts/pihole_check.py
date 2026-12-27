#!/usr/bin/env python3
"""
pihole_check.py — does the live Pi-hole still answer, block ads and hold the repo's blocklists?
Used by scripts/pi-deploy.sh around every deploy. Read-only: DNS lookups and a read-only gravity.db.

    pihole_check.py snapshot [--lan IP] > before.json        how Pi-hole is doing now
    pihole_check.py check [--before before.json] [--lan IP] [--wait 60] [--interval 5]
    pihole_check.py blocks [--lan IP] [--wait 0]              only: is an ad domain blocked?
    pihole_check.py speed --history speed.json [--recheck 20] how fast does it answer? (never fails a deploy)

What it looks at, each through 127.0.0.1 and the Pi's LAN address (--lan), port 53:
  answers  pi.hole resolves
  outside  a normal site resolves (PIHOLE_CHECK_NAME, default cloudflare.com; empty: skipped)
  blocks   an ad domain that is in gravity gets Pi-hole's blocked reply (dns.blocking.mode).
           It takes the first of PIHOLE_CHECK_BLOCKED that gravity holds, else any gravity domain,
           and never one on the allowlist, so it doesn't depend on what a list adds or drops.
  lists    every list in config/pihole/adlists.txt is in gravity.db, switched on and loaded
           (downloaded now or earlier, with domains). A list you switched off is left alone.

`check` with --before (a snapshot taken before the deploy): something that worked before and
doesn't now is a PROBLEM (exit 1; pi-deploy.sh rolls the update back when it touched the
containers). Something that wasn't right before either is a WARNING (exit 0, pi-deploy.sh sends an
alert, since going back a commit wouldn't fix it). A lookup that fails only because the upstream
DNS doesn't answer the Pi either (internet down) is never a PROBLEM.
`blocks`: exit 0 blocked, 1 Pi-hole answers but doesn't block, 2 couldn't tell.
Exit 2 always means the check itself couldn't run: never a reason to undo a deploy.

`speed` times lookups through 127.0.0.1: a cached one (PIHOLE_CHECK_NAME asked again, median of 10)
and a new one (a made-up name under it, so it goes to the upstream: median of 5), plus a new one
asked straight from the Pi to the first upstream, which tells a slow internet from a slow Pi-hole.
It compares them with the usual (median of the last 10 runs in --history, after at least 3) and
adds this run. Slow means over twice the usual AND over it by a margin (10 ms cached, 75 ms new), so
a busy Pi's jitter doesn't count, and it must still be slow when timed again --recheck seconds later.
Exit 1 slow (pi-deploy.sh sends an alert, never a rollback), 0 not slow or no verdict yet.

Env: PIHOLE_CONTAINER (pihole), PIHOLE_CHECK_PORT (53), PIHOLE_CHECK_NAME (cloudflare.com),
     PIHOLE_CHECK_BLOCKED (comma-separated ad domains to try first)
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
import random
import re
import socket
import statistics
import struct
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = "/etc/pihole/gravity.db"
DEFAULT_BLOCKED = ("doubleclick.net", "ad.doubleclick.net", "googleadservices.com",
                   "pagead2.googlesyndication.com", "adservice.google.com", "ads.yahoo.com")
NAME_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")
URL_RE = re.compile(r"^(https|file)://[A-Za-z0-9._~:/?#@!$&()*+,;=%-]+$")
WHERE = {"local": "127.0.0.1", "lan": "the LAN address"}
FIX_LISTS = "on the Pi: bash scripts/pihole-adlists.sh (adds a missing list), docker exec pihole pihole -g (downloads again)"


def env(name: str, default: str) -> str:
    v = os.environ.get(name)
    return default if v is None else v.strip()


# ── DNS: one A lookup over UDP (TCP for tests), no dig needed ──────────────────────────────────
def build_query(name: str, qid: int) -> bytes:
    q = struct.pack(">HHHHHH", qid, 0x0100, 1, 0, 0, 0)
    for label in name.rstrip(".").split("."):
        q += bytes([len(label)]) + label.encode("ascii")
    return q + b"\0" + struct.pack(">HH", 1, 1)


RCODES = {0: "NOERROR", 1: "FORMERR", 2: "SERVFAIL", 3: "NXDOMAIN", 4: "NOTIMP", 5: "REFUSED"}


def parse_answer(data: bytes, qid: int) -> tuple[str, list[str]] | None:
    """(rcode, IPv4 addresses) of a reply, or None when it isn't one to this query."""
    if len(data) < 12 or struct.unpack(">H", data[:2])[0] != qid:
        return None
    flags, qd, an = struct.unpack(">HHH", data[2:8])

    def skip(off: int) -> int:
        while True:
            n = data[off]
            if n == 0:
                return off + 1
            if n & 0xC0 == 0xC0:
                return off + 2
            off += n + 1
    try:
        off = 12
        for _ in range(qd):
            off = skip(off) + 4
        addrs = []
        for _ in range(an):
            off = skip(off)
            rtype, _cls, _ttl, rdlen = struct.unpack(">HHIH", data[off:off + 10])
            off += 10
            if rtype == 1 and rdlen == 4:
                addrs.append(".".join(str(b) for b in data[off:off + 4]))
            off += rdlen
    except (IndexError, struct.error):
        return None
    return RCODES.get(flags & 0xF, str(flags & 0xF)), addrs


def lookup(server: str, name: str, port: int = 53, timeout: float = 3.0) -> dict:
    """{"ok": answered at all, "rcode", "addrs"}. ok False = no reply (timeout, refused port)."""
    qid = random.randrange(65536)
    q = build_query(name, qid)
    tcp = os.environ.get("PIHOLE_CHECK_TCP") == "1"   # tests: the Pi runner may only use TCP locally
    try:
        if tcp:
            with socket.create_connection((server, port), timeout=timeout) as s:
                s.sendall(struct.pack(">H", len(q)) + q)
                buf = b""
                while len(buf) < 2 or len(buf) < 2 + struct.unpack(">H", buf[:2])[0]:
                    chunk = s.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
                data = buf[2:]
        else:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.settimeout(timeout)
                s.sendto(q, (server, port))
                data = s.recv(4096)
    except OSError:
        return {"ok": False, "rcode": "", "addrs": []}
    parsed = parse_answer(data, qid)
    if parsed is None:
        return {"ok": False, "rcode": "", "addrs": []}
    return {"ok": True, "rcode": parsed[0], "addrs": parsed[1]}


def resolves(r: dict) -> bool:
    return r["ok"] and r["rcode"] == "NOERROR" and any(a != "0.0.0.0" for a in r["addrs"])


def is_blocked(r: dict, mode: str) -> bool:
    """Pi-hole's blocked reply for dns.blocking.mode (NULL, the default: 0.0.0.0; NXDOMAIN; NODATA:
    no address; IP / IP_NODATA_AAAA: Pi-hole's own address, so a private one)."""
    if not r["ok"]:
        return False
    addrs, rcode, mode = r["addrs"], r["rcode"], (mode or "").upper()
    if "0.0.0.0" in addrs:
        return True
    if mode == "NXDOMAIN":
        return rcode == "NXDOMAIN"
    if mode == "NODATA":
        return rcode == "NOERROR" and not addrs
    if mode.startswith("IP"):
        return bool(addrs) and all(ipaddress.ip_address(a).is_private for a in addrs)
    if mode == "NULL":
        return False
    return rcode == "NXDOMAIN" or (rcode == "NOERROR" and not addrs)   # mode unknown


# ── the Pi-hole container: settings and gravity.db, read-only ──────────────────────────────────
class Pihole:
    def __init__(self, ctr: str):
        self.ctr = ctr
        self.docker = ["docker"]

    def run(self, *args: str, timeout: int = 30) -> str:
        r = subprocess.run([*self.docker, *args], capture_output=True, text=True, timeout=timeout)
        if r.returncode != 0 and self.docker == ["docker"] and "permission denied" in r.stderr.lower():
            self.docker = ["sudo", "-n", "docker"]
            return self.run(*args, timeout=timeout)
        if r.returncode != 0:
            raise RuntimeError(f"docker {' '.join(args[:3])}: {(r.stderr or r.stdout).strip()[:200]}")
        return r.stdout

    def running(self) -> bool:
        try:
            return self.run("inspect", "-f", "{{.State.Running}}", self.ctr).strip() == "true"
        except RuntimeError as e:
            if "no such" in str(e).lower():
                return False
            raise

    def config(self, key: str) -> str:
        return self.run("exec", self.ctr, "pihole-FTL", "--config", key).strip()

    def sql(self, query: str) -> list[dict]:
        out = self.run("exec", self.ctr, "pihole-FTL", "sqlite3", "-readonly", "-json", DB, query,
                       timeout=60)
        return json.loads(out) if out.strip() else []


def lit(v: str) -> str:
    return "'" + v.replace("'", "''") + "'"


def candidates() -> list[str]:
    raw = env("PIHOLE_CHECK_BLOCKED", ",".join(DEFAULT_BLOCKED))
    return [d for d in (x.strip().lower() for x in raw.split(",")) if NAME_RE.match(d)]


def pick_blocked(ph: Pihole) -> str | None:
    """An ad domain gravity blocks (and the allowlist doesn't let through), or None when gravity
    holds nothing. The known ones first, so the same name is used run after run."""
    allowed = "SELECT domain FROM domainlist WHERE enabled = 1 AND type = 0"
    # gravity keeps adblock lines as "||domain^": an allowlisted domain is skipped in both forms
    base = ("SELECT g.domain AS d FROM gravity g JOIN adlist a ON a.id = g.adlist_id AND a.enabled = 1"
            f" WHERE g.domain NOT IN ({allowed})"
            " AND g.domain NOT IN (SELECT '||' || domain || '^' FROM domainlist WHERE enabled = 1 AND type = 0)")
    cands = candidates()
    if cands:
        forms = [f for d in cands for f in (lit(d), lit(f"||{d}^"))]
        found = {row["d"].strip("|^") for row in ph.sql(f"{base} AND g.domain IN ({', '.join(forms)})")}
        found -= {r["domain"] for r in ph.sql(f"{allowed} AND domain IN ({', '.join(map(lit, cands))})")}
        for d in cands:
            if d in found:
                return d
    # any plain domain (or an adblock "||domain^" line), the first ones found: cheap even on a big gravity
    rows = ph.sql(f"{base} AND (g.domain NOT GLOB '*[^a-z0-9.-]*' OR"
                  " (g.domain GLOB '||*^' AND substr(g.domain, 3, length(g.domain) - 3) NOT GLOB '*[^a-z0-9.-]*'))"
                  " AND g.domain LIKE '%.%' LIMIT 20")
    for row in rows:
        d = row["d"].strip("|^")
        if NAME_RE.match(d) and not ph.sql(f"{allowed} AND domain = {lit(d)}"):
            return d
    return None


def repo_lists(path: Path) -> list[tuple[str, str]]:
    """(address, note) from config/pihole/adlists.txt, read as scripts/pihole-adlists.sh reads it."""
    out = []
    if not path.is_file():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        url, *rest = line.split(None, 1)
        if URL_RE.match(url):
            out.append((url, rest[0].strip() if rest else ""))
    return out


def list_state(row: dict | None) -> str:
    """loaded · off (switched off, left alone) · missing · failed (didn't download, no copy) · empty"""
    if row is None:
        return "missing"
    if not int(row.get("enabled") or 0):
        return "off"
    status, number = int(row.get("status") or 0), int(row.get("number") or 0)
    if status == 4:
        return "failed"
    return "loaded" if number > 0 else "empty"   # 1 new · 2 unchanged · 3 older copy used


def upstream_servers(text: str) -> list[tuple[str, int]]:
    """dns.upstreams ("[ 1.1.1.1, 9.9.9.9#53 ]") → [(ip, port)] for its IPv4 servers that the Pi
    itself can ask (not 127.x, which is the container's own loopback)."""
    out = []
    for ip, port in re.findall(r"(\d{1,3}(?:\.\d{1,3}){3})(?:#(\d+))?", text):
        try:
            ipaddress.IPv4Address(ip)
        except ValueError:
            continue
        if ipaddress.IPv4Address(ip).is_loopback:
            continue   # a resolver inside the container (unbound): not reachable from the Pi itself
        out.append((ip, int(port or 53)))
    return out


def sample(ph: Pihole, lan: str, lists_file: Path, *, with_lists: bool = True) -> dict:
    """How the live Pi-hole is doing right now. Raises RuntimeError when docker can't be read."""
    port = int(env("PIHOLE_CHECK_PORT", "53") or 53)
    outside = env("PIHOLE_CHECK_NAME", "cloudflare.com")
    st: dict = {"running": ph.running(), "ts": time.time()}
    if not st["running"]:
        return st
    addrs = {"local": "127.0.0.1"}
    if lan and lan != "127.0.0.1":
        addrs["lan"] = lan
    try:
        st["mode"] = ph.config("dns.blocking.mode")
        active = ph.config("dns.blocking.active").lower()
        st["blocking_active"] = True if active == "true" else False if active == "false" else None
    except RuntimeError:
        st["mode"], st["blocking_active"] = "", None
    try:
        st["blocked_name"] = pick_blocked(ph)
        st["gravity_error"] = ""
    except (RuntimeError, ValueError, KeyError) as e:
        st["blocked_name"], st["gravity_error"] = None, str(e)[:200]
    st["answers"], st["outside"], st["blocks"] = {}, {}, {}
    for key, ip in addrs.items():
        st["answers"][key] = resolves(lookup(ip, "pi.hole", port))
        if outside:
            st["outside"][key] = resolves(lookup(ip, outside, port))
        if st["blocked_name"]:
            st["blocks"][key] = is_blocked(lookup(ip, st["blocked_name"], port), st["mode"])
    st["upstream"] = None
    if outside and not all(st["outside"].values()):
        # does the upstream answer the Pi itself? If not, it's the internet, not Pi-hole
        try:
            ups = upstream_servers(ph.config("dns.upstreams"))
        except RuntimeError:
            ups = []
        st["upstream"] = any(resolves(lookup(ip, outside, p)) for ip, p in ups[:2]) if ups else None
    if with_lists:
        st["lists"] = {}
        wanted = repo_lists(lists_file)
        if wanted:
            try:
                rows = {r["address"]: r for r in ph.sql("SELECT address, enabled, status, number FROM adlist")}
                st["lists"] = {url: list_state(rows.get(url)) for url, _ in wanted}
            except (RuntimeError, ValueError, KeyError) as e:
                st["lists_error"] = str(e)[:200]
        st["list_names"] = {url: note or url for url, note in wanted}
    return st


def evaluate(before: dict | None, now: dict) -> tuple[list[str], list[str], list[str]]:
    """(problems, warnings, oks) for one sample. Pure, so it is easy to test.
    A problem is something that worked in `before` and doesn't now; with no `before` (or Pi-hole not
    running then) nothing can be a problem, only a warning."""
    problems: list[str] = []
    warnings: list[str] = []
    oks: list[str] = []
    b = before if before and before.get("running") else None

    def worse(was_ok: bool | None, text: str) -> None:
        (problems if was_ok else warnings).append(text)

    if not now.get("running"):
        if b:
            problems.append("Pi-hole isn't running (it was before the update)")
        return problems, warnings, oks
    answering = {}
    for key, ok in now.get("answers", {}).items():
        answering[key] = ok
        if ok:
            continue
        worse(b and b.get("answers", {}).get(key), f"Pi-hole doesn't answer DNS through {WHERE[key]}")
    if all(now.get("answers", {}).values()):
        oks.append("answers DNS")
    out_bad = [k for k, ok in now.get("outside", {}).items() if not ok and answering.get(k)]
    if out_bad:
        name = env("PIHOLE_CHECK_NAME", "cloudflare.com")
        where = " and ".join(WHERE[k] for k in out_bad)
        if now.get("upstream") is False:
            warnings.append(f"A normal site ({name}) doesn't resolve through Pi-hole on {where}, but the"
                            " upstream DNS doesn't answer the Pi either (internet down?)")
        else:
            worse(b and all(b.get("outside", {}).get(k) for k in out_bad),
                  f"A normal site ({name}) doesn't resolve through Pi-hole on {where}")
    elif now.get("outside"):
        oks.append("normal sites resolve")
    if now.get("blocking_active") is False:
        warnings.append("Ad blocking is switched off in Pi-hole (dns.blocking.active)")
    elif now.get("gravity_error"):
        warnings.append(f"Couldn't read Pi-hole's gravity.db: {now['gravity_error']}")
    elif not now.get("blocked_name"):
        worse(b and b.get("blocked_name"), "Pi-hole's gravity holds no domains, so nothing gets blocked")
    else:
        bad = [k for k, ok in now.get("blocks", {}).items() if not ok and answering.get(k)]
        if bad:
            worse(b and all(b.get("blocks", {}).get(k) for k in bad),
                  f"Pi-hole doesn't block an ad domain ({now['blocked_name']}) through "
                  + " and ".join(WHERE[k] for k in bad))
        else:
            oks.append(f"blocks ads ({now['blocked_name']})")
    if now.get("lists_error"):
        warnings.append(f"Couldn't read Pi-hole's blocklists: {now['lists_error']}")
    names = now.get("list_names", {})
    why = {"missing": "isn't in gravity.db", "failed": "didn't download and has no older copy",
           "empty": "has no domains loaded"}
    loaded = 0
    for url, state in now.get("lists", {}).items():
        label = names.get(url, url)
        if state == "loaded":
            loaded += 1
        elif state == "off":
            oks.append(f"{label}: switched off on the Pi, left alone")
        else:
            worse(b and b.get("lists", {}).get(url) == "loaded",
                  f"Pi-hole blocklist {label} {why.get(state, state)} (fix {FIX_LISTS})")
    if loaded:
        oks.append(f"{loaded} repo blocklist(s) loaded")
    return problems, warnings, oks


def dns_trouble(problems: list[str], warnings: list[str]) -> bool:
    """Worth waiting for: something that worked before and doesn't now, with DNS or blocking, which
    can settle after a swap (a list doesn't by itself). A warning was wrong before too: no wait."""
    return any("blocklist" not in p for p in problems)


def watch(before: dict | None, take, *, wait: float, interval: float,
          sleep=time.sleep, clock=time.monotonic) -> tuple[list[str], list[str], list[str]]:
    deadline = clock() + wait
    while True:
        problems, warnings, oks = evaluate(before, take())
        if not dns_trouble(problems, warnings) or clock() >= deadline:
            return problems, warnings, oks
        sleep(interval)


# ── lookup speed (pi-deploy.sh step 6d) ────────────────────────────────────────────────────────
SPEED_KEEP = 10                               # runs kept in the history
SPEED_MIN_RUNS = 3                            # a verdict needs this many earlier runs
SPEED_FACTOR = 2.0                            # slow: over twice the usual...
SPEED_MARGIN = {"cached": 10.0, "new": 75.0}  # ...and over it by this many ms
SPEED_LABEL = {"cached": "cached lookup", "new": "new lookup", "upstream": "upstream from the Pi"}


def timed(server: str, name: str, port: int, timeout: float = 3.0) -> float | None:
    """ms for one answered lookup (any address, NXDOMAIN too), None when nothing came back."""
    t = time.perf_counter()
    r = lookup(server, name, port, timeout)
    ms = (time.perf_counter() - t) * 1000
    return ms if r["ok"] and r["rcode"] in ("NOERROR", "NXDOMAIN") else None


def fresh_name(base: str) -> str:
    """A name no cache holds yet, under a real domain, so the answer comes from the upstream."""
    return f"phspeed-{random.getrandbits(48):012x}.{base}"


def median_ms(xs: list[float | None], n: int) -> float | None:
    """Median of the answered lookups, None when fewer than half of the n answered."""
    got = [x for x in xs if x is not None]
    return round(statistics.median(got), 1) if got and len(got) * 2 > n else None


def measure(server: str, port: int, name: str, *, cached_n: int = 10, new_n: int = 5) -> dict:
    timed(server, name, port)                 # puts the name in the cache
    cached = [timed(server, name, port) for _ in range(cached_n)]
    timed(server, fresh_name(name), port)     # warms the path (DNSSEC keys) before new names are timed
    new = [timed(server, fresh_name(name), port) for _ in range(new_n)]
    return {"cached": median_ms(cached, cached_n), "new": median_ms(new, new_n)}


def measure_upstream(ups: list[tuple[str, int]], name: str, n: int = 3) -> float | None:
    if not ups:
        return None
    ip, port = ups[0]
    return median_ms([timed(ip, fresh_name(name), port) for _ in range(n)], n)


def usual_speed(history: list[dict]) -> dict:
    """The usual ms per kind: median of the earlier runs, once there are SPEED_MIN_RUNS of them."""
    usual = {}
    for key in SPEED_LABEL:
        past = [h[key] for h in history if isinstance(h.get(key), (int, float))]
        if len(past) >= SPEED_MIN_RUNS:
            usual[key] = round(statistics.median(past), 1)
    return usual


def slow_kinds(usual: dict, now: dict) -> list[str]:
    """Which of cached / new is slow now. Pure, so it is easy to test."""
    out = []
    for key, margin in SPEED_MARGIN.items():
        u, v = usual.get(key), now.get(key)
        if u is not None and v is not None and v > max(u * SPEED_FACTOR, u + margin):
            out.append(key)
    return out


def fmt_ms(v: float | None) -> str:
    if v is None:
        return "no answer"
    return f"{v:.1f} ms" if v < 10 else f"{v:.0f} ms"


def speed_lines(now: dict, usual: dict, slow: list[str], runs: int) -> list[str]:
    """What `speed` prints: SPEED per kind, SUMMARY, then SLOW / NOTE when it is slow."""
    lines = []
    for key, label in SPEED_LABEL.items():
        if key == "upstream" and now.get(key) is None:
            continue
        lines.append(f"SPEED: {label} {fmt_ms(now.get(key))}"
                     + (f" (usual {fmt_ms(usual[key])})" if key in usual else ""))
    summary = f"cached {fmt_ms(now.get('cached'))}, new {fmt_ms(now.get('new'))}"
    if usual.get("cached") is not None and usual.get("new") is not None:
        summary += f" (usual {fmt_ms(usual['cached'])} / {fmt_ms(usual['new'])})"
    elif runs < SPEED_MIN_RUNS:
        summary += f" (learning the usual speed: {runs} of {SPEED_MIN_RUNS} runs)"
    lines.append(f"SUMMARY: {summary}")
    for key in slow:
        lines.append(f"SLOW: {SPEED_LABEL[key]}s take {fmt_ms(now[key])}, usually {fmt_ms(usual[key])}")
    if "new" in slow:
        u, v = usual.get("upstream"), now.get("upstream")
        if u is not None and v is not None and v > max(u * SPEED_FACTOR, u + SPEED_MARGIN["new"]):
            lines.append(f"NOTE: the upstream DNS is slow from the Pi itself too ({fmt_ms(v)}, usually"
                         f" {fmt_ms(u)}), so it's likely the internet or the upstream, not Pi-hole")
        elif u is not None and v is not None:
            lines.append(f"NOTE: the upstream answers the Pi itself as fast as usual ({fmt_ms(v)}),"
                         " so the delay is in Pi-hole")
    return lines


def load_history(path: Path) -> list[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [h for h in data if isinstance(h, dict)][-SPEED_KEEP:] if isinstance(data, list) else []


def save_history(path: Path, history: list[dict]) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(history[-SPEED_KEEP:]), encoding="utf-8")
    os.replace(tmp, path)


def speed(ph: Pihole, history_file: Path, recheck: float, sleep=time.sleep) -> int:
    if not ph.running():
        print("Pi-hole isn't running here, nothing to time")
        return 0
    port = int(env("PIHOLE_CHECK_PORT", "53") or 53)
    name = env("PIHOLE_CHECK_NAME", "cloudflare.com").lower()
    if not NAME_RE.match(name):
        name = "cloudflare.com"
    try:
        ups = upstream_servers(ph.config("dns.upstreams"))
    except RuntimeError:
        ups = []

    def take() -> dict:
        now = measure("127.0.0.1", port, name)
        now["upstream"] = measure_upstream(ups, name)
        return now
    history = load_history(history_file)
    usual = usual_speed(history)
    now = take()
    if now["cached"] is None and now["new"] is None:
        print("Pi-hole lookup timing couldn't run: no lookup through 127.0.0.1 was answered")
        return 2
    slow = slow_kinds(usual, now)
    if slow and recheck > 0:   # one slow moment (a deploy still settling, a CI job) isn't a slowdown
        sleep(recheck)
        again = take()
        now = {k: min((v for v in (now.get(k), again.get(k)) if v is not None), default=None) for k in now}
        slow = slow_kinds(usual, now)
    history.append({"ts": int(time.time()), **now})
    try:
        save_history(history_file, history)
    except OSError as e:
        print(f"(couldn't save the timing history: {e})")
    for line in speed_lines(now, usual, slow, len(history) - 1):
        print(line)
    return 1 if slow else 0


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sp = sub.add_parser("speed")
    sp.add_argument("--history", required=True, help="JSON file with the last runs' timings (kept up to date)")
    sp.add_argument("--recheck", type=float, default=20, help="seconds before timing a slow result again")
    for name in ("snapshot", "check", "blocks"):
        p = sub.add_parser(name)
        p.add_argument("--lan", default="", help="the Pi's LAN address, checked as well as 127.0.0.1")
        p.add_argument("--lists", default=str(ROOT / "config" / "pihole" / "adlists.txt"))
        if name != "snapshot":
            p.add_argument("--wait", type=float, default=60 if name == "check" else 0)
            p.add_argument("--interval", type=float, default=5)
        if name == "check":
            p.add_argument("--before", default="")
    a = ap.parse_args(argv)
    ph = Pihole(env("PIHOLE_CONTAINER", "pihole") or "pihole")
    if a.cmd == "speed":
        try:
            return speed(ph, Path(a.history), a.recheck)
        except (RuntimeError, subprocess.TimeoutExpired, OSError) as e:
            print(f"Pi-hole lookup timing couldn't run: {e}")
            return 2
    lists = Path(a.lists)
    try:
        if a.cmd == "snapshot":
            json.dump(sample(ph, a.lan, lists), sys.stdout)
            print()
            return 0
        if a.cmd == "blocks":
            deadline = time.monotonic() + a.wait
            while True:
                st = sample(ph, a.lan, lists, with_lists=False)
                blocks = st.get("blocks", {})
                if st.get("running") and blocks and all(blocks.values()):
                    print(f"blocked: {st['blocked_name']}")
                    return 0
                if time.monotonic() >= deadline:
                    break
                time.sleep(a.interval)
            if not st.get("running") or not any(st.get("answers", {}).values()):
                print("pihole doesn't answer, so blocking can't be checked")
                return 2
            if st.get("gravity_error"):
                print(f"couldn't read gravity.db: {st['gravity_error']}")
                return 2
            if st.get("blocking_active") is False:
                print("ad blocking is switched off")
            elif not st.get("blocked_name"):
                print("gravity holds no domains")
            else:
                print(f"{st['blocked_name']} isn't blocked: "
                      + ", ".join(f"{WHERE[k]} {'ok' if v else 'not blocked'}" for k, v in blocks.items()))
            return 1
        before = None
        if a.before:
            try:
                before = json.loads(Path(a.before).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                before = None   # no snapshot: nothing counts as broken by the deploy
        problems, warnings, oks = watch(before, lambda: sample(ph, a.lan, lists),
                                        wait=a.wait, interval=a.interval)
    except (RuntimeError, subprocess.TimeoutExpired, OSError) as e:   # a broken check is no verdict
        print(f"Pi-hole check couldn't run: {e}")
        return 2
    for o in oks:
        print(f"OK: {o}")
    for w in warnings:
        print(f"WARNING: {w}")
    for p in problems:
        print(f"PROBLEM: {p}")
    if not (oks or warnings or problems):
        print("Pi-hole isn't running here, nothing to check")
    elif not problems:
        print("Pi-hole check passed" + (" (with warnings)" if warnings else ""))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
