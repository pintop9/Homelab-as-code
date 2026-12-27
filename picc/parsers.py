"""Turn command output into model objects. Pure functions: easy to test with sample text."""
from __future__ import annotations

import calendar
import ipaddress
import json
import re
import time

from .model import Container, Disk, Health, Job, Listener, Service

SEP = "@@PICC@@"   # section marker in the one-shot health script


def local_times(text: str) -> str:
    """Docker's own timestamps (2026-12-02T21:05:00.123456789Z) on this machine's clock."""
    def fix(m):
        t = calendar.timegm(time.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S"))
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t))
    return re.sub(r"\b([2-9]\d{3}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.\d+)?Z", fix, text)


# ── health ──────────────────────────────────────────────────────────────────

def cpu_times(stat_line: str) -> tuple[int, int]:
    """First line of /proc/stat -> (busy, total) jiffies."""
    parts = stat_line.split()
    if not parts or parts[0] != "cpu":
        return 0, 0
    nums = [int(x) for x in parts[1:]]
    idle = nums[3] + (nums[4] if len(nums) > 4 else 0)   # idle + iowait
    total = sum(nums[:8])                                  # guest time is already in user
    return total - idle, total


def cpu_percent(prev: tuple[int, int] | None, cur: tuple[int, int]) -> float | None:
    if not prev:
        return None
    busy = cur[0] - prev[0]
    total = cur[1] - prev[1]
    if total <= 0:
        return None
    return max(0.0, min(100.0, 100.0 * busy / total))


def parse_meminfo(text: str) -> tuple[int, int]:
    vals = {}
    for line in text.splitlines():
        k, _, rest = line.partition(":")
        if rest:
            vals[k.strip()] = int(rest.split()[0])
    total = vals.get("MemTotal", 0)
    avail = vals.get("MemAvailable", vals.get("MemFree", 0))
    return total, avail


# WSL's own read-only plumbing (kernel headers image, GPU drivers, its init): always "full" or not
# yours, so it would only raise false alarms when picc reads a Windows PC through WSL
_WSL_MOUNTS = ("/usr/lib/wsl/", "/usr/lib/modules/", "/usr/src/linux-headers-", "/mnt/wsl")


def parse_df(text: str) -> list[Disk]:
    """`df -P -k` output. Skips tiny boot partitions' duplicates, bind mounts of the same disk and
    WSL's internal mounts."""
    disks, seen = [], set()
    for line in text.splitlines()[1:]:
        parts = line.split()
        if len(parts) < 6 or not parts[1].isdigit():
            continue
        src, size, used, mount = parts[0], int(parts[1]), int(parts[2]), " ".join(parts[5:])
        if size == 0 or (src, size) in seen or mount == "/init" or mount.startswith(_WSL_MOUNTS):
            continue
        seen.add((src, size))
        disks.append(Disk(mount=mount, used_kb=used, size_kb=size))
    return disks


def parse_health(text: str, prev_cpu: tuple[int, int] | None) -> tuple[Health, tuple[int, int]]:
    """Output of LiveSource's health script: sections split by SEP."""
    secs = [s.strip("\n") for s in text.split(SEP)]
    secs += [""] * (8 - len(secs))
    loadavg, meminfo, stat, uptime, temps, df, nproc, hostname = secs[:8]
    h = Health()
    try:
        a, b, c = (float(x) for x in loadavg.split()[:3])
        h.load = (a, b, c)
    except ValueError:
        pass
    h.mem_total_kb, h.mem_available_kb = parse_meminfo(meminfo)
    cur = cpu_times(stat.splitlines()[0] if stat else "")
    h.cpu_percent = cpu_percent(prev_cpu, cur)
    try:
        h.uptime_s = float(uptime.split()[0])
    except (ValueError, IndexError):
        pass
    readings = [int(t) for t in temps.split() if t.lstrip("-").isdigit()]
    if readings:
        h.temp_c = max(readings) / 1000.0
    h.disks = parse_df(df)
    h.cores = int(nproc) if nproc.strip().isdigit() else 1
    h.hostname = hostname.strip() or "?"
    return h, cur


# ── docker ──────────────────────────────────────────────────────────────────

def _labels(raw: str) -> dict[str, str]:
    out = {}
    for item in (raw or "").split(","):
        k, _, v = item.partition("=")
        if k:
            out[k.strip()] = v.strip()
    return out


def parse_docker_ps(text: str) -> list[Container]:
    """`docker ps -a --no-trunc=false --format '{{json .}}'`, one JSON object per line."""
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        d = json.loads(line)
        out.append(Container(
            name=d.get("Names", "").split(",")[0],
            image=d.get("Image", ""),
            state=d.get("State", "").lower(),
            status=d.get("Status", ""),
            ports=d.get("Ports", ""),
            group=_labels(d.get("Labels", "")).get("pi.group", ""),
            id=d.get("ID", "")[:12],
        ))
    return out


def apply_docker_stats(containers: list[Container], text: str) -> None:
    """`docker stats --no-stream --format '{{json .}}'` -> fill cpu / mem in place."""
    by_name = {c.name: c for c in containers}
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        d = json.loads(line)
        c = by_name.get(d.get("Name", ""))
        if c and c.state == "running":   # stats can be a few seconds old
            c.cpu = d.get("CPUPerc", "")
            c.mem = d.get("MemUsage", "")


_PORT_RE = re.compile(r"(?:\d{1,3}(?:\.\d{1,3}){3}|\[?[0-9a-fA-F:]*\]?):(\d+)(?:-(\d+))?->\d+(?:-\d+)?/(tcp|udp)")


def published_ports(containers: list[Container]) -> dict[tuple[str, int], str]:
    """(proto, host port) -> container name, from docker's Ports column."""
    out = {}
    for c in containers:
        for m in _PORT_RE.finditer(c.ports):
            first = int(m.group(1))
            last = int(m.group(2) or first)
            for p in range(first, last + 1):
                out[(m.group(3), p)] = c.name
    return out


# ── systemd ─────────────────────────────────────────────────────────────────

def parse_list_units(text: str) -> list[Service]:
    """`systemctl list-units --type=service --all --no-legend --plain --no-pager`."""
    out = []
    for line in text.splitlines():
        line = line.strip().lstrip("●* ").strip()
        parts = line.split(None, 4)
        if len(parts) < 4 or not parts[0].endswith(".service"):
            continue
        out.append(Service(unit=parts[0], load=parts[1], active=parts[2], sub=parts[3],
                           description=parts[4] if len(parts) > 4 else ""))
    return out


def parse_show_blocks(text: str) -> list[dict[str, str]]:
    """`systemctl show <pattern> -p A,B` prints key=value blocks split by blank lines."""
    blocks, cur = [], {}
    for line in text.splitlines():
        if not line.strip():
            if cur:
                blocks.append(cur)
                cur = {}
            continue
        k, _, v = line.partition("=")
        cur[k] = f"{cur[k]}\n{v}" if k in cur else v    # TimersMonotonic can repeat
    if cur:
        blocks.append(cur)
    return blocks


def is_custom_unit(fragment_path: str) -> bool:
    """Units you (or a script in this repo) wrote live in /etc/systemd/system; packages use /lib or /usr/lib."""
    return fragment_path.startswith("/etc/systemd/system/")


def _columns(header: str, names: list[str]) -> list[tuple[str, int]]:
    cols = []
    for n in names:
        i = header.find(n)
        if i >= 0:
            cols.append((n, i))
    return sorted(cols, key=lambda c: c[1])


def _span(seconds: float) -> str:
    s = int(abs(seconds))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}min"
    if s < 86400:
        h, m = divmod(s // 60, 60)
        return f"{h}h {m}min" if m else f"{h}h"
    d = s // 86400
    return f"{d} day{'s' if d != 1 else ''}"


def _usec(v) -> float | None:
    """A list-timers JSON timestamp (microseconds since 1970) -> seconds, or None for 'never'."""
    if isinstance(v, (int, float)) and 0 < v < 2**63 - 1:
        return v / 1_000_000
    return None


def _timers_json(text: str, now: float) -> list[dict[str, str]]:
    """`systemctl list-timers --all --output=json`: timestamps are numbers, so nothing to slice."""
    rows = []
    for d in json.loads(text):
        unit = d.get("unit") or ""
        if not unit.endswith(".timer"):
            continue
        row = {"UNIT": unit, "ACTIVATES": d.get("activates") or ""}
        nxt, last = _usec(d.get("next")), _usec(d.get("last"))
        row["NEXT"] = time.strftime("%a %Y-%m-%d %H:%M", time.localtime(nxt)) if nxt else "-"
        row["LEFT"] = f"{_span(nxt - now)} left" if nxt else "-"
        row["LAST"] = time.strftime("%a %Y-%m-%d %H:%M", time.localtime(last)) if last else "-"
        row["PASSED"] = f"{_span(now - last)} ago" if last else "-"
        rows.append(row)
    return rows


def parse_list_timers(text: str, now: float | None = None) -> list[dict[str, str]]:
    """`systemctl list-timers --all`, as JSON (systemd's --output=json, preferred) or as its text
    table. The table is the fallback for an older systemctl without JSON: its columns are fixed
    width and the dates contain spaces, so each line is sliced at the header's column starts
    (LocalRunner pins LC_ALL=C.UTF-8, so the headers are always the English ones)."""
    stripped = text.lstrip()
    if stripped.startswith("["):
        try:
            return _timers_json(stripped, time.time() if now is None else now)
        except (ValueError, TypeError, AttributeError):
            return []
    lines = text.splitlines()
    hdr_i = next((i for i, l in enumerate(lines) if l.startswith("NEXT") and "UNIT" in l), None)
    if hdr_i is None:
        return []
    cols = _columns(lines[hdr_i], ["NEXT", "LEFT", "LAST", "PASSED", "UNIT", "ACTIVATES"])
    rows = []
    for line in lines[hdr_i + 1:]:
        if not line.strip():
            break           # blank line before "N timers listed."
        row = {}
        for j, (name, start) in enumerate(cols):
            end = cols[j + 1][1] if j + 1 < len(cols) else None
            row[name] = line[start:end].strip() if end else line[start:].strip()
        if row.get("UNIT", "").endswith(".timer"):
            rows.append(row)
    return rows


def _when(date: str, rel: str) -> str:
    """Friendly 'in 3min' / '2h ago' from list-timers' columns."""
    if not date or date in ("-", "n/a"):
        return "never" if not rel or rel in ("-", "n/a") else rel
    rel = rel.strip()
    if not rel or rel in ("-", "n/a"):
        return date
    if rel.endswith(" left"):
        return "in " + rel.removesuffix(" left")
    if rel.endswith(" ago"):
        return rel
    return rel


def timer_jobs(timers_text: str, show_text: str, now: float | None = None) -> list[Job]:
    """Join list-timers with `systemctl show *.timer -p Id,FragmentPath,TimersCalendar,TimersMonotonic`."""
    meta = {b.get("Id", ""): b for b in parse_show_blocks(show_text)}
    rows = parse_list_timers(timers_text, now)
    listed = {r["UNIT"] for r in rows}
    # A paused (disabled + stopped) timer can drop out of list-timers; keep yours visible so they
    # can be resumed.
    for unit, m in meta.items():
        if unit.endswith(".timer") and unit not in listed and is_custom_unit(m.get("FragmentPath", "")):
            rows.append({"UNIT": unit, "ACTIVATES": m.get("Unit", ""), "NEXT": "-", "LEFT": "-",
                         "LAST": "-", "PASSED": "-"})
    jobs = []
    for r in rows:
        unit = r["UNIT"]
        m = meta.get(unit, {})
        nxt = r.get("NEXT", "")
        left = r.get("LEFT", "")
        if nxt and nxt not in ("-", "n/a") and left and not left.endswith(("left", "ago")):
            left += " left"
        last = r.get("LAST", "")
        passed = r.get("PASSED", "")
        if last and last not in ("-", "n/a") and passed and not passed.endswith(("left", "ago")):
            passed += " ago"
        paused = bool(m) and m.get("ActiveState", "active") != "active"
        jobs.append(Job(
            kind="timer",
            name=unit.removesuffix(".timer"),
            schedule=describe_timer(m.get("TimersCalendar", ""), m.get("TimersMonotonic", "")) or "see details",
            paused=paused,
            next_run="paused" if paused else _when(nxt, left),
            last_run=_when(last, passed),
            command=r.get("ACTIVATES", "") or m.get("Unit", ""),
            source=m.get("FragmentPath", "") or unit,
            user="root",
            custom=is_custom_unit(m.get("FragmentPath", "")),
        ))
    return jobs


def describe_timer(calendar: str, monotonic: str) -> str:
    """TimersCalendar='{ OnCalendar=*-*-* 03:00:00 ; next_elapse=... }' and
    TimersMonotonic='{ OnUnitActiveUSec=5min ; next_elapse=... }' -> 'every 5min'."""
    parts = []
    for m in re.finditer(r"On(\w+?)(?:USec|Sec)?=([^;}]+)", monotonic or ""):
        what, val = m.group(1), m.group(2).strip()
        if what in ("UnitActive", "UnitInactive"):
            parts.append(f"every {val}")
        elif what in ("Boot", "Startup"):
            parts.append(f"{val} after boot")
    for m in re.finditer(r"OnCalendar=([^;}]+)", calendar or ""):
        parts.append(describe_calendar(m.group(1).strip()))
    return ", ".join(dict.fromkeys(parts))


_DAYS = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]
_DAY_ABBR = {d[:3]: d for d in _DAYS}


def describe_calendar(spec: str) -> str:
    """Common OnCalendar forms -> English. Anything else is returned as written."""
    s = spec.strip()
    simple = {"minutely": "every minute", "hourly": "every hour", "daily": "every day at 00:00",
              "weekly": "every Monday at 00:00", "monthly": "on the 1st of every month",
              "yearly": "once a year", "annually": "once a year"}
    if s in simple:
        return simple[s]
    m = re.fullmatch(r"(?:(\w{3}(?:[,.-]+\w{3})*) )?\*-\*-\* (\d{2}):(\d{2})(?::00)?", s)
    if m:
        days, hh, mm = m.groups()
        if not days:
            return f"every day at {hh}:{mm}"
        if "-" in days or "." in days:
            a, b = re.split(r"\.\.|-", days)[0], re.split(r"\.\.|-", days)[-1]
            return f"{_DAY_ABBR.get(a, a)} to {_DAY_ABBR.get(b, b)} at {hh}:{mm}"
        names = [_DAY_ABBR.get(d, d) for d in days.split(",")]
        return f"every {' and '.join(names)} at {hh}:{mm}"
    return s


# ── cron ────────────────────────────────────────────────────────────────────

_CRON_NICK = {
    "@reboot": "at boot", "@hourly": "every hour", "@daily": "every day at 00:00",
    "@midnight": "every day at 00:00", "@weekly": "every Sunday at 00:00",
    "@monthly": "on the 1st of every month at 00:00", "@yearly": "every 1 January at 00:00",
    "@annually": "every 1 January at 00:00",
}


def _dow(field: str) -> str | None:
    def name(x: str) -> str:
        x = x.strip()
        if x.isdigit():
            return _DAYS[int(x) % 7]
        return _DAY_ABBR.get(x[:3].capitalize(), x)
    if re.fullmatch(r"\w+-\w+", field):
        a, b = field.split("-")
        return f"{name(a)} to {name(b)}"
    if re.fullmatch(r"\w+(,\w+)*", field):
        names = [name(x) for x in field.split(",")]
        return "every " + " and ".join(names)
    return None


def describe_cron(expr: str) -> str:
    """'0 3 * * 0' -> 'every Sunday at 03:00'. Falls back to the raw expression."""
    expr = expr.strip()
    if expr.startswith("@"):
        return _CRON_NICK.get(expr, expr)
    f = expr.split()
    if len(f) != 5:
        return expr
    mi, hr, dom, mon, dow = f
    if f == ["*"] * 5:
        return "every minute"
    m = re.fullmatch(r"\*/(\d+)", mi)
    if m and hr == dom == mon == dow == "*":
        return f"every {m.group(1)} minutes"
    if mi.isdigit() and hr == dom == mon == dow == "*":
        return f"every hour at :{int(mi):02d}"
    m = re.fullmatch(r"\*/(\d+)", hr)
    if mi.isdigit() and m and dom == mon == dow == "*":
        return f"every {m.group(1)} hours at :{int(mi):02d}"
    if mi.isdigit() and hr.isdigit():
        at = f"{int(hr):02d}:{int(mi):02d}"
        if dom == mon == dow == "*":
            return f"every day at {at}"
        if dom == mon == "*":
            d = _dow(dow)
            if d:
                return f"{d} at {at}"
        if dow == mon == "*" and dom.isdigit():
            return f"on day {dom} of every month at {at}"
    return expr


PAUSED_MARK = "#picc-paused# "   # picc pauses a cron line by commenting it out with this prefix


def parse_crontab(text: str, source: str, user: str, has_user_field: bool) -> list[Job]:
    """A user crontab (`crontab -l`) or a system one (/etc/crontab, /etc/cron.d/*: extra user column)."""
    jobs = []
    for raw in text.splitlines():
        line = raw.strip()
        paused = line.startswith(PAUSED_MARK)
        if paused:
            line = line[len(PAUSED_MARK):].strip()
        if not line or line.startswith("#"):
            continue
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*\s*=", line):
            continue                       # MAILTO=, PATH=, SHELL=
        if line.startswith("@"):
            parts = line.split(None, 2 if has_user_field else 1)
            expr, rest = parts[0], parts[1:]
        else:
            parts = line.split(None, 6 if has_user_field else 5)
            if len(parts) < (7 if has_user_field else 6):
                continue
            expr, rest = " ".join(parts[:5]), parts[5:]
        who = user
        if has_user_field and rest:
            who, rest = rest[0], rest[1:]
        cmd = rest[0] if rest else ""
        system = "run-parts" in cmd or (source.startswith("/etc/cron.d/") and _is_os_cron(source))
        jobs.append(Job(kind="cron", name=_cron_name(cmd), schedule=describe_cron(expr),
                        command=cmd, source=source, user=who, custom=not system, raw=expr,
                        paused=paused, line=raw, next_run="paused" if paused else ""))
    return jobs


def set_cron_paused(crontab: str, line: str, paused: bool) -> str:
    """Pause (comment out with PAUSED_MARK) or resume one exact crontab line. Raises LookupError
    if the line isn't there any more (someone edited the crontab since picc read it)."""
    lines = crontab.splitlines()
    for i, l in enumerate(lines):
        if l == line:
            bare = l[len(PAUSED_MARK):] if l.startswith(PAUSED_MARK) else l
            lines[i] = PAUSED_MARK + bare if paused else bare
            return "\n".join(lines) + "\n"
    raise LookupError("that line isn't in the crontab any more")


_OS_CRON_FILES = {"e2scrub_all", "php", "sysstat", "anacron", "popularity-contest", "raspi-firmware"}


def _is_os_cron(path: str) -> bool:
    return path.rsplit("/", 1)[-1] in _OS_CRON_FILES


_TEST_FLAGS = {"-e", "-d", "-f", "-x", "-s", "-r", "-w", "-L", "-h"}
# "/bin/bash /path/script.sh": name the script, not the program that runs it
_INTERPRETERS = {"bash", "sh", "dash", "env", "python", "python3", "nice", "ionice", "flock"}


def _cron_name(cmd: str) -> str:
    """A short name for a cron command: the first script or program path in it, else its first word."""
    toks = cmd.split()
    prev = ""
    for tok in toks:
        # skip redirect targets (>> /var/log/x) and test operands ([ -x /path ], test -e /path)
        if "/" in tok and not prev.startswith(">") and not tok.startswith(">") and prev not in _TEST_FLAGS:
            base = tok.rstrip("/;").rsplit("/", 1)[-1]
            if base in _INTERPRETERS:
                prev = tok
                continue
            if base:
                return base[:40]
        prev = tok
    return (toks[0] if toks else cmd)[:40]


def parse_cron_bundle(text: str) -> list[Job]:
    """Output of LiveSource's cron script: '##SRC <kind> <name>' headers then file contents."""
    jobs, kind, name, buf = [], None, "", []

    def flush():
        if kind == "user":
            jobs.extend(parse_crontab("\n".join(buf), f"crontab of {name}", name, False))
        elif kind == "file":
            jobs.extend(parse_crontab("\n".join(buf), name, "root", True))
        elif kind == "parts":
            for script in buf:
                script = script.strip()
                if script:
                    jobs.append(Job(kind="cron", name=script, schedule=f"{name} (run-parts)",
                                    command=f"/etc/cron.{name}/{script}", source=f"/etc/cron.{name}",
                                    user="root", custom=False))
    for line in text.splitlines():
        if line.startswith("##SRC "):
            flush()
            _, kind, name = (line.split(None, 2) + ["", ""])[:3]
            buf = []
        else:
            buf.append(line)
    flush()
    return jobs


# ── listeners ───────────────────────────────────────────────────────────────

_PROC_RE = re.compile(r'\("([^"]+)",pid=(\d+)')


def parse_ss(text: str, merge: bool = True) -> list[Listener]:
    """`ss -tulpnH`: Netid State Recv-Q Send-Q Local:Port Peer:Port [Process].
    merge=False keeps one row per address, so owners can be worked out per socket before merging."""
    out: list[Listener] = []
    seen: dict[str, Listener] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 5 or parts[0] not in ("tcp", "udp"):
            continue
        local = parts[4]
        addr, _, port = local.rpartition(":")
        if not port.isdigit():
            continue
        addr = addr.strip("[]") or "*"
        if addr in ("*", "::"):
            addr = "0.0.0.0"     # IPv4 and IPv6 "everything" are one row: same port, same reach
        procs = _PROC_RE.findall(" ".join(parts[6:]))
        l = Listener(proto=parts[0], address=addr, port=int(port),
                     process=procs[0][0] if procs else "", pid=int(procs[0][1]) if procs else None)
        if l.key in seen:
            if not seen[l.key].process and l.process:
                seen[l.key].process, seen[l.key].pid = l.process, l.pid
            continue
        seen[l.key] = l
        out.append(l)
    if merge:
        out = merge_listeners(out)
    out.sort(key=lambda l: (l.port, l.proto, l.address))
    return out


def merge_listeners(ls: list[Listener]) -> list[Listener]:
    """One row per port: a program that listens on every address (Samba's nmbd does, once per network
    and per Docker bridge) is one row with all its addresses. Rows stay apart when the reach differs
    (this machine only vs. whole network) or the program or its pid differs (two instances can belong to
    two different services), and a row whose program isn't known
    never joins a named one: it could be another program, so it isn't given that one's name."""
    groups: dict[tuple, list[Listener]] = {}
    for l in ls:
        groups.setdefault((l.proto, l.port, l.local_only, l.process, l.pid), []).append(l)
    out = [_merge(rows) for rows in groups.values()]
    out.sort(key=lambda l: (l.port, l.proto, l.address))
    return out


def _merge(rows: list[Listener]) -> Listener:
    addrs = sorted({l.address for l in rows}, key=lambda a: (a != "0.0.0.0", a))
    first = rows[0]
    return Listener(proto=first.proto, address=addrs[0], port=first.port, process=first.process,
                    pid=first.pid, owner=first.owner, guessed=any(l.guessed for l in rows), addresses=addrs,
                    candidates=sorted({p for l in rows for p in l.candidates}))


# ── who owns a port, without root ───────────────────────────────────────────
# Without root, ss can't show which program owns another user's socket. Two cheap reads still say a
# lot: /proc/net/* gives each socket's user id, and `ps` lists the running programs and their users.

SOCKETS_SCRIPT = (
    "ps -eo uid=,pid=,comm=; "
    "for f in tcp tcp6 udp udp6; do echo \"##NET $f\"; cat /proc/net/$f 2>/dev/null; done"
)


def _proc_net_addr(h: str) -> str:
    """/proc/net's hex address (little-endian per 32-bit word) -> how ss writes it ("0.0.0.0" for any)."""
    b = bytes.fromhex(h)
    b = b"".join(b[i:i + 4][::-1] for i in range(0, len(b), 4))
    ip = ipaddress.ip_address(b)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return "0.0.0.0" if ip.is_unspecified else str(ip)


def parse_sockets(text: str) -> tuple[list[tuple[int, int, str]], dict[tuple[str, int, str], set[int]]]:
    """SOCKETS_SCRIPT -> ([(uid, pid, program)], {(proto, port, address): {uid of each listening socket}})."""
    procs: list[tuple[int, int, str]] = []
    socks: dict[tuple[str, int, str], set[int]] = {}
    proto = ""
    for line in text.splitlines():
        if line.startswith("##NET "):
            proto = line.split()[1].rstrip("6")
            continue
        parts = line.split()
        if not proto:
            p = line.split(None, 2)
            if len(p) == 3 and p[0].isdigit() and p[1].isdigit():
                procs.append((int(p[0]), int(p[1]), p[2].strip()))
            continue
        # sl local_address rem_address st tx:rx tr:when retrnsmt uid timeout inode
        if len(parts) < 8 or parts[0] == "sl":
            continue
        if parts[3] != ("0A" if proto == "tcp" else "07"):     # TCP LISTEN / UDP unconnected
            continue
        try:
            addr, port = parts[1].rsplit(":", 1)
            key = (proto, int(port, 16), _proc_net_addr(addr))
            uid = int(parts[7])
        except (ValueError, IndexError):
            continue
        socks.setdefault(key, set()).add(uid)
    return procs, socks


def guess_programs(listeners: list[Listener], procs: list[tuple[int, int, str]],
                   socks: dict[tuple[str, int, str], set[int]]) -> None:
    """Name the program behind each listener ss couldn't name (one row per address: run it before
    merge_listeners). Only when one answer fits: the program that owns that well-known port is running
    as the socket's user, or the socket's user (not root) runs just one program."""
    from .model import PORT_PROGRAMS
    for l in listeners:
        if l.process:
            continue
        uids = socks.get((l.proto, l.port, l.address.split("%")[0]), set())
        cands = [p for p in procs if p[0] in uids] if uids else procs
        hits = [p for p in cands if p[2] in PORT_PROGRAMS.get(l.port, ())]
        if not hits and uids and 0 not in uids:
            if len({p[2] for p in cands}) == 1:
                hits = cands
        if len({p[2] for p in hits}) == 1:
            # one program, but /proc/net can't say which of its processes owns the socket: with several
            # (smbd forks per client, avahi has a helper) the pid stays unknown and the owner is only
            # named when all of them belong to the same service (see LiveSource._fill_owners)
            pids = sorted({p[1] for p in hits})
            l.process, l.guessed = hits[0][2], True
            if len(pids) == 1:
                l.pid = pids[0]
            else:
                l.candidates = pids


_CG_DOCKER = re.compile(r"docker[-/]([0-9a-f]{12,64})")
_CG_SERVICE = re.compile(r"/([^/\s]+\.service)\b")


def owner_from_cgroup(cgroup: str, containers_by_id: dict[str, str]) -> str:
    """/proc/<pid>/cgroup -> container name or systemd service name."""
    m = _CG_DOCKER.search(cgroup)
    if m:
        return containers_by_id.get(m.group(1)[:12], "container " + m.group(1)[:12])
    services = _CG_SERVICE.findall(cgroup)
    if services:
        return services[-1].removesuffix(".service")
    return ""
