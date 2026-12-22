#!/usr/bin/env python3
"""pihole_list_health.py: weekly check-up of Pi-hole's blocklists. Reads only, changes nothing.

For each blocklist on the running Pi-hole:
  - can its address still be downloaded, and when did its author last change it
    (dead list, or one nobody maintains any more)
  - when Pi-hole last refreshed it, and whether that download worked (Pi-hole's own status)
  - how many domains it adds, and how many of them no other list has (a list that is
    almost all duplicates of the others costs memory and gravity time for nothing)
And for each domain in config/pihole/never-block.txt (the tunnel, DNS, updates, the bot):
  - is it on a blocklist or your deny list, does your allowlist save it, and what does Pi-hole
    actually answer for it right now

Usage (on the Pi, from the repo):
    python3 scripts/pihole_list_health.py              the report
    python3 scripts/pihole_list_health.py --telegram   the report, also sent to the bot's owner
    python3 scripts/pihole_list_health.py --json       for tools
    sudo bash scripts/install-pihole-list-health.sh    every Sunday at 09:00, sent to Telegram

Read-only on purpose: gravity.db is opened read-only (pihole-FTL sqlite3 -readonly), downloads are
HEAD requests (or a 1-byte GET when a server refuses HEAD), and the live check is one DNS lookup per
domain. It never adds, removes, switches or rebuilds anything; fixing what it finds is your call.

Exit: 0 all fine, 1 something to look at, 2 couldn't run (no docker, Pi-hole not running).

Env: PIHOLE_CONTAINER (pihole), PIHOLE_NEVER_BLOCK_FILE (config/pihole/never-block.txt),
     PIHOLE_DNS (127.0.0.1:53, empty = no live lookups), PIHOLE_LIST_STALE_DAYS (10: Pi-hole refreshes
     lists weekly), PIHOLE_LIST_AUTHOR_DAYS (180: no change upstream for this long = unmaintained),
     PIHOLE_LIST_OVERLAP (90: percent of a list's domains also on other lists = mostly duplicate),
     PIHOLE_LIST_NOTIFY_ENV (scripts/gsbot/.env: TELEGRAM_BOT_TOKEN + TELEGRAM_ALLOWED_USER_ID)
"""
from __future__ import annotations

import argparse
import email.utils
import json
import os
import random
import re
import shutil
import socket
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = "/etc/pihole/gravity.db"
OK, WARN, BAD, OFF = "ok", "warn", "bad", "off"
ICON = {OK: "✅", WARN: "⚠️", BAD: "❌", OFF: "⏸"}
DAY = 86400
UA = "pi-blocklist-check/1 (read-only HEAD)"


def env(name: str, default: str) -> str:
    v = os.environ.get(name)
    return default if v is None else v.strip()


def env_int(name: str, default: int) -> int:
    try:
        return int(env(name, str(default)))
    except ValueError:
        return default


# ── reading Pi-hole ─────────────────────────────────────────────────────────

class CantRun(RuntimeError):
    pass


class Pihole:
    """gravity.db through `docker exec <ctr> pihole-FTL sqlite3 -readonly`."""

    def __init__(self, container: str = "pihole"):
        self.container = container
        self.docker = ["docker"]
        if shutil.which("docker") is None:
            raise CantRun("docker isn't installed here")
        if subprocess.run(["docker", "info"], capture_output=True).returncode != 0:
            if subprocess.run(["sudo", "-n", "docker", "info"], capture_output=True).returncode == 0:
                self.docker = ["sudo", "-n", "docker"]
            else:
                raise CantRun("can't reach docker")
        r = subprocess.run(self.docker + ["inspect", "-f", "{{.State.Running}}", container],
                           capture_output=True, text=True)
        if r.stdout.strip() != "true":
            raise CantRun(f"the {container} container isn't running")

    def sql(self, query: str, timeout: int = 600) -> list[list[str]]:
        r = subprocess.run(self.docker + ["exec", self.container, "pihole-FTL", "sqlite3", "-readonly",
                                          "-separator", "\t", DB, query],
                           capture_output=True, text=True, timeout=timeout)
        if r.returncode != 0:
            raise CantRun(f"couldn't read gravity.db: {(r.stderr or r.stdout).strip()[:200]}")
        return [line.split("\t") for line in r.stdout.splitlines() if line.strip()]


# adlist.type 0 = blocklist (1 = allowlist, left out). Tabs and newlines in a comment would break rows.
Q_LISTS = ("SELECT id, enabled, number, invalid_domains, status, COALESCE(date_updated, 0), "
           "REPLACE(REPLACE(REPLACE(COALESCE(comment, ''), char(9), ' '), char(10), ' '), char(13), ' '), "
           "address FROM adlist WHERE type = 0 ORDER BY id")

# One pass over gravity: for every set of lists, how many domains are on exactly those lists.
# Adblock entries (||example.com^) count as the plain name, so they match a hosts list's entry.
Q_OVERLAP = ("WITH g AS (SELECT DISTINCT adlist_id AS l, REPLACE(REPLACE(domain, '||', ''), '^', '') AS d "
             "FROM gravity), s AS (SELECT d, group_concat(l) AS ls FROM (SELECT * FROM g ORDER BY l) "
             "GROUP BY d) SELECT ls, COUNT(*) FROM s GROUP BY ls")

# domainlist.type: 0 exact allow, 1 exact deny, 2 regex allow, 3 regex deny
Q_DOMAINLIST = "SELECT type, domain FROM domainlist WHERE enabled = 1"


@dataclass
class AdList:
    id: int
    address: str
    enabled: bool = True
    number: int = 0
    invalid: int = 0
    status: int = 0
    updated: int = 0         # unix time Pi-hole last downloaded it
    comment: str = ""
    # filled in by the checks
    unique: int = 0          # domains no other list has
    total: int = 0           # distinct domains (adblock entries as plain names)
    most_with: str = ""      # the list sharing the most of its domains
    most_with_pct: int = 0
    http: str = ""           # "200", "404", "error: ..."
    author_changed: int = 0  # Last-Modified, unix time
    level: str = OK
    notes: list[str] = field(default_factory=list)

    @property
    def name(self) -> str:
        c = re.sub(r"\s*\(config/pihole/adlists\.txt\)\s*$", "", self.comment).strip()
        if c:
            return c
        u = urllib.parse.urlsplit(self.address)
        path = u.path.rstrip("/")
        return (u.netloc + ("/…/" + path.rsplit("/", 1)[-1] if path.count("/") > 1 else path)) or self.address


def int_or(v: str, d: int = 0) -> int:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return d


def parse_lists(rows: list[list[str]]) -> list[AdList]:
    out = []
    for r in rows:
        if len(r) < 8:
            continue
        out.append(AdList(id=int_or(r[0]), enabled=r[1] == "1", number=int_or(r[2]), invalid=int_or(r[3]),
                          status=int_or(r[4]), updated=int_or(r[5]), comment=r[6],
                          address="\t".join(r[7:])))
    return out


def apply_overlap(lists: list[AdList], rows: list[list[str]]) -> None:
    """rows: (comma-separated list ids, domain count). Sets total, unique, most_with on each list."""
    by_id = {a.id: a for a in lists}
    pair: dict[tuple[int, int], int] = {}
    for r in rows:
        if len(r) < 2:
            continue
        ids = sorted({int_or(x, -1) for x in r[0].split(",")} - {-1})
        n = int_or(r[1])
        for i in ids:
            if i in by_id:
                by_id[i].total += n
                if len(ids) == 1:
                    by_id[i].unique += n
                for j in ids:
                    if j != i:
                        pair[(i, j)] = pair.get((i, j), 0) + n
    for a in lists:
        best = max(((n, j) for (i, j), n in pair.items() if i == a.id), default=None)
        if best and a.total:
            a.most_with = by_id[best[1]].name if best[1] in by_id else f"list {best[1]}"
            a.most_with_pct = round(100 * best[0] / a.total)


# ── checking a list's address (read-only: HEAD, or a 1-byte GET) ──────────────

def probe(url: str, timeout: int = 20) -> tuple[str, int]:
    """(http status or "error: why", Last-Modified as unix time or 0)."""
    if url.startswith("file://"):
        return ("file", 0)   # a local file; Pi-hole's own status says whether it read it
    last = ""
    for method, headers in (("HEAD", {}), ("GET", {"Range": "bytes=0-0"})):
        req = urllib.request.Request(url, method=method, headers={"User-Agent": UA, **headers})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                lm = r.headers.get("Last-Modified")
                return (str(r.status), parse_http_date(lm))
        except urllib.error.HTTPError as e:
            last = str(e.code)
            if e.code not in (403, 405, 501):     # servers that refuse HEAD say one of these
                return (last, 0)
        except (urllib.error.URLError, OSError, ValueError) as e:
            reason = getattr(e, "reason", e)
            return (f"error: {reason}"[:80], 0)
    return (last, 0)


def parse_http_date(v: str | None) -> int:
    if not v:
        return 0
    try:
        return int(email.utils.parsedate_to_datetime(v).timestamp())
    except (TypeError, ValueError, IndexError):
        return 0


# ── grading a list ──────────────────────────────────────────────────────────

def ago(t: int, now: float) -> str:
    d = int((now - t) // DAY)
    return "today" if d <= 0 else ("yesterday" if d == 1 else f"{d}d ago")


def grade(a: AdList, now: float, stale_days: int, author_days: int, overlap_pct: int) -> None:
    def flag(level: str, note: str) -> None:
        a.notes.append(note)
        if (level, a.level) in ((BAD, OK), (BAD, WARN), (WARN, OK)):
            a.level = level

    if not a.enabled:
        a.level = OFF
        a.notes.append("switched off")
        return
    if a.http and a.http not in ("file",) and not a.http.startswith("2"):
        flag(BAD, f"can't download it now ({a.http if a.http.startswith('error') else 'HTTP ' + a.http})")
    if a.status == 4:
        flag(BAD, "Pi-hole's last download failed and it has no copy")
    elif a.status == 3:
        flag(WARN, "Pi-hole's last download failed, it uses an older copy")
    if a.number <= 0:
        flag(BAD, "adds no domains")
    if not a.updated:
        flag(WARN, "Pi-hole never downloaded it")
    elif now - a.updated > stale_days * DAY:
        flag(WARN, f"Pi-hole last refreshed it {ago(a.updated, now)}")
    if a.author_changed and now - a.author_changed > author_days * DAY:
        flag(WARN, f"its author last changed it {ago(a.author_changed, now)}, maybe unmaintained")
    shared = 100 - round(100 * a.unique / a.total) if a.total else 0
    if a.most_with and shared >= overlap_pct:
        flag(WARN, f"{shared}% of it is on other lists too ({a.most_with_pct}% on {a.most_with} alone), "
                   f"only {a.unique:,} domains of its own")


# ── never-block domains ─────────────────────────────────────────────────────

DOMAIN = re.compile(r"^(?=.{1,253}$)([a-z0-9_]([a-z0-9_-]{0,61}[a-z0-9_])?\.)+[a-z]{2,63}$")


def read_never_block(path: Path) -> list[tuple[str, str]]:
    out = []
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        d, _, note = line.partition(" ")
        d = d.lower().rstrip(".")
        if DOMAIN.match(d):
            out.append((d, note.strip()))
    return out


def candidates(d: str) -> list[str]:
    """gravity entries that would block d: d itself, or an adblock entry for d or a parent."""
    parts = d.split(".")
    out = [d]
    for i in range(len(parts) - 1):
        out.append("||" + ".".join(parts[i:]) + "^")
    return out


def sql_lit(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def q_gravity_hits(domains: list[str]) -> str:
    cands = sorted({c for d in domains for c in candidates(d)})
    return ("SELECT domain, adlist_id FROM gravity WHERE domain IN (" + ", ".join(map(sql_lit, cands)) + ")")


def regex_hit(patterns: list[str], d: str) -> str:
    for p in patterns:
        core = p.split(";", 1)[0]   # Pi-hole regex extensions (;querytype=...) aren't part of the match
        try:
            if re.search(core, d):
                return p
        except re.error:
            continue
    return ""


@dataclass
class NeverBlock:
    domain: str
    note: str = ""
    lists: list[str] = field(default_factory=list)   # blocklists that have it (or a parent, adblock style)
    denied: str = ""                                 # your deny-list entry that matches
    allowed: str = ""                                # your allow-list entry that saves it
    live: str = ""                                   # "blocked (0.0.0.0)", "resolves", "no answer", ""
    level: str = OK


def check_never_block(items: list[tuple[str, str]], gravity_rows: list[list[str]],
                      domainlist_rows: list[list[str]], lists: list[AdList],
                      live: dict[str, str]) -> list[NeverBlock]:
    names = {a.id: a.name for a in lists}
    on: dict[str, list[tuple[str, int]]] = {}
    for r in gravity_rows:
        if len(r) >= 2:
            on.setdefault(r[0], []).append((r[0], int_or(r[1])))
    exact = {0: set(), 1: set()}
    rx = {2: [], 3: []}
    for r in domainlist_rows:
        if len(r) < 2:
            continue
        t = int_or(r[0], -1)
        if t in exact:
            exact[t].add(r[1].lower())
        elif t in rx:
            rx[t].append(r[1])
    out = []
    for d, note in items:
        nb = NeverBlock(d, note)
        for c in candidates(d):
            for entry, lid in on.get(c, []):
                label = names.get(lid, f"list {lid}") + ("" if entry == d else f" ({entry})")
                if label not in nb.lists:
                    nb.lists.append(label)
        nb.denied = (d if d in exact[1] else "") or regex_hit(rx[3], d)
        nb.allowed = (d if d in exact[0] else "") or regex_hit(rx[2], d)
        nb.live = live.get(d, "")
        if nb.live.startswith("blocked"):
            nb.level = BAD
        elif (nb.lists or nb.denied) and not nb.allowed:
            nb.level = BAD
        elif nb.lists or nb.denied:
            nb.level = WARN
        out.append(nb)
    return out


# ── live lookup through Pi-hole (one A query, read-only) ────────────────────

def dns_a(server: str, name: str, timeout: float = 3.0) -> str:
    host, _, port = server.partition(":")
    qid = random.randint(0, 0xFFFF)
    q = struct.pack(">HHHHHH", qid, 0x0100, 1, 0, 0, 0)
    for label in name.split("."):
        q += bytes([len(label)]) + label.encode()
    q += b"\0" + struct.pack(">HH", 1, 1)
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(timeout)
            s.sendto(q, (host, int(port or 53)))
            data, _ = s.recvfrom(4096)
    except (OSError, ValueError):
        return ""
    return read_a_answer(data, qid)


def read_a_answer(data: bytes, qid: int) -> str:
    try:
        if len(data) < 12 or struct.unpack(">H", data[:2])[0] != qid:
            return ""
        flags, qd, an = struct.unpack(">HHH", data[2:8])
        rcode = flags & 0xF
        off = 12

        def skip(o: int) -> int:
            while True:
                n = data[o]
                if n == 0:
                    return o + 1
                if n & 0xC0 == 0xC0:
                    return o + 2
                o += n + 1

        for _ in range(qd):
            off = skip(off) + 4
        addrs = []
        for _ in range(an):
            off = skip(off)
            typ, _c, _t, rdlen = struct.unpack(">HHIH", data[off:off + 10])
            off += 10
            if typ == 1 and rdlen == 4:
                addrs.append(socket.inet_ntoa(data[off:off + 4]))
            off += rdlen
    except (IndexError, struct.error):
        return ""
    if "0.0.0.0" in addrs:
        return "blocked (0.0.0.0)"
    if addrs:
        return "resolves"
    return {3: "doesn't exist (NXDOMAIN)", 2: "no answer (SERVFAIL)", 5: "refused"}.get(rcode, "no address")


# ── the report ──────────────────────────────────────────────────────────────

def render(lists: list[AdList], nbs: list[NeverBlock], now: float, host: str = "") -> str:
    on = [a for a in lists if a.enabled]
    worst = max((a.level for a in lists), key=[OFF, OK, WARN, BAD].index, default=OK)
    nb_worst = max((n.level for n in nbs), key=[OK, WARN, BAD].index, default=OK)
    head = ICON[BAD] if BAD in (worst, nb_worst) else (ICON[WARN] if WARN in (worst, nb_worst) else ICON[OK])
    lines = [f"{head} Pi-hole blocklist check{(' · ' + host) if host else ''} · {time.strftime('%Y-%m-%d', time.localtime(now))}",
             f"{len(on)} blocklist{'s' if len(on) != 1 else ''} on, {sum(a.number for a in on):,} domains", ""]
    for a in lists:
        bits = [f"{a.number:,} domains"]
        if a.enabled and a.total and len(on) > 1:
            bits.append(f"{a.unique:,} only here")
        if a.updated:
            bits.append(f"refreshed {ago(a.updated, now)}")
        if a.author_changed:
            bits.append(f"changed upstream {ago(a.author_changed, now)}")
        lines.append(f"{ICON[a.level]} {a.name}: " + ", ".join(bits))
        for n in a.notes if a.level in (WARN, BAD) else []:
            lines.append(f"    • {n}")
    lines.append("")
    bad = [n for n in nbs if n.level != OK]
    if not nbs:
        lines.append("Never-block check: no domains listed")
    elif not bad:
        lines.append(f"{ICON[OK]} Never-block check: none of the {len(nbs)} critical domains is blocked")
    else:
        lines.append(f"{ICON[nb_worst]} Never-block check: {len(bad)} of {len(nbs)} critical domains need a look")
        for n in bad:
            why = []
            if n.lists:
                why.append("on " + "; ".join(n.lists))
            if n.denied:
                why.append(f"on your deny list ({n.denied})")
            if n.allowed:
                why.append(f"only your allowlist saves it ({n.allowed})")
            if n.live and n.live != "resolves":
                why.append(f"Pi-hole now: {n.live}")
            lines.append(f"    {ICON[n.level]} {n.domain}{(' (' + n.note + ')') if n.note else ''}: " + ", ".join(why))
    lines.append("")
    lines.append("Read-only check: nothing on Pi-hole was changed.")
    return "\n".join(lines)


def exit_code(lists: list[AdList], nbs: list[NeverBlock]) -> int:
    return 1 if any(x.level in (WARN, BAD) for x in [*lists, *nbs]) else 0


def send_telegram(text: str, env_file: Path) -> bool:
    """To the bot's owner with the bot's own token (same as pihole-backup.sh). Never prints the token."""
    if not env_file.is_file():
        return False
    vals = {}
    for line in env_file.read_text().splitlines():
        k, _, v = line.partition("=")
        vals[k.strip()] = v.strip().strip('"').strip("'")
    token, chat = vals.get("TELEGRAM_BOT_TOKEN", ""), vals.get("TELEGRAM_ALLOWED_USER_ID", "").split(",")[0].strip()
    if not token or not chat:
        return False
    if len(text) > 4000:
        text = text[:3990] + "\n…"
    data = urllib.parse.urlencode({"chat_id": chat, "text": text, "disable_web_page_preview": "true"}).encode()
    try:
        with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data=data, timeout=20) as r:
            return r.status == 200
    except (urllib.error.URLError, OSError):
        return False


def run(ph, args, now: float | None = None, probe_fn=probe, dns_fn=dns_a) -> tuple[str, dict, int]:
    now = time.time() if now is None else now
    lists = parse_lists(ph.sql(Q_LISTS))
    if lists:
        apply_overlap(lists, ph.sql(Q_OVERLAP))
    for a in lists:
        if a.enabled and not args.no_net:
            a.http, a.author_changed = probe_fn(a.address)
        grade(a, now, env_int("PIHOLE_LIST_STALE_DAYS", 10), env_int("PIHOLE_LIST_AUTHOR_DAYS", 180),
              env_int("PIHOLE_LIST_OVERLAP", 90))
    nb_file = Path(env("PIHOLE_NEVER_BLOCK_FILE", str(ROOT / "config" / "pihole" / "never-block.txt")))
    items = read_never_block(nb_file) if nb_file.is_file() else []
    nbs: list[NeverBlock] = []
    if items:
        server = env("PIHOLE_DNS", "127.0.0.1:53")
        live = {d: dns_fn(server, d) for d, _ in items} if server and not args.no_net else {}
        nbs = check_never_block(items, ph.sql(q_gravity_hits([d for d, _ in items])), ph.sql(Q_DOMAINLIST),
                                lists, live)
    text = render(lists, nbs, now, socket.gethostname())
    data = {"lists": [asdict(a) | {"name": a.name} for a in lists], "never_block": [asdict(n) for n in nbs]}
    return text, data, exit_code(lists, nbs)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Read-only weekly check of Pi-hole's blocklists.")
    p.add_argument("--json", action="store_true", help="print JSON instead of the report")
    p.add_argument("--telegram", action="store_true", help="also send the report to the bot's owner")
    p.add_argument("--no-net", action="store_true", help="skip the download and live DNS checks")
    args = p.parse_args(argv)
    notify = Path(env("PIHOLE_LIST_NOTIFY_ENV", str(ROOT / "scripts" / "gsbot" / ".env")))
    try:
        text, data, rc = run(Pihole(env("PIHOLE_CONTAINER", "pihole")), args)
    except (CantRun, subprocess.TimeoutExpired) as e:
        msg = f"⚠️ Pi-hole blocklist check couldn't run: {e}"
        print(msg, file=sys.stderr)
        if args.telegram:
            send_telegram(msg, notify)
        return 2
    print(json.dumps(data, indent=2) if args.json else text)
    if args.telegram and not send_telegram(text, notify):
        print(f"(couldn't send it to Telegram: check {notify})", file=sys.stderr)
    return rc


if __name__ == "__main__":
    sys.exit(main())
