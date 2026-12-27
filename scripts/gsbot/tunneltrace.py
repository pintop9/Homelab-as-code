"""
🛰 Tunnel recorder: where does the data get lost when the Cloudflare tunnel goes bad?

No command. On 2026-12-25 all four tunnel connections died within seconds of each other and a
stream stopped, while the router, DNS and three internet addresses kept answering. Afterwards
nothing could show whether the provider, the router or Cloudflare was to blame.

Every TRACE_EVERY seconds this looks at the tunnel's connections in the kernel's own list (`ss`,
read-only, no traffic). When two or more are stuck (what they send isn't confirmed, again and
again), or all are gone for GONE_CHECKS looks in a row (a restart of the tunnel is over sooner), it records for about two minutes, in TRACE_ROUNDS rounds:
  • each tunnel connection: re-sent data, waiting data, how long since Cloudflare was heard
  • `ping` to every step on the way (router, provider, …) to the tunnel's Cloudflare addresses and,
    to compare, to TRACE_COMPARE
and once more after the tunnel is well again, as the normal picture to compare with.
One text file per incident in TRACE_DIR, the newest TRACE_KEEP are kept. It never touches the
tunnel. A step in the middle that answers few pings while the last one answers all is normal:
routers answer pings when they have time. Loss that starts at a step and stays to the end is real.

Settings (.env, all optional)
  TUNNEL_TRACE           on | off
  TUNNEL_TRACE_DIR       /opt/logs/tunnel-trace
  TUNNEL_TRACE_COMPARE   1.1.1.1,8.8.8.8
"""
from __future__ import annotations

import asyncio
import os
import re
import subprocess
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor


def _env(name: str, default: str) -> str:
    return (os.getenv(name) or default).strip()


ON = _env("TUNNEL_TRACE", "on").lower() != "off"
TRACE_DIR = _env("TUNNEL_TRACE_DIR", "/opt/logs/tunnel-trace")
TRACE_COMPARE = [h for h in re.split(r"[\s,]+", _env("TUNNEL_TRACE_COMPARE", "1.1.1.1,8.8.8.8"))
                 if re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", h)]
EDGE_PORT = 7844        # cloudflared's port at Cloudflare
TRACE_EVERY = 10
TRACE_ROUNDS = 5
TRACE_GAP = 15          # seconds between rounds
TRACE_KEEP = 30
GONE_CHECKS = 4         # looks in a row without any connection: 30 seconds, longer than a restart takes
QUIET = 600             # at most one recording per this many seconds
WELL_WAIT = 900         # how long to wait for the tunnel to be well again, for the normal picture
MAX_HOPS = 10
PINGS = 10

_LOCK = asyncio.Lock()
_last = -1e9            # time.monotonic() of the last recording
_gone = 0               # looks in a row without any connection
_edges: list[str] = []  # Cloudflare addresses last seen: still known once the connections are gone


# =============================================================
# 🔎 the tunnel's connections
# =============================================================
def _run(cmd: list[str], timeout: float) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def connections() -> list[dict] | None:
    """The tunnel's open connections. None when `ss` itself failed: that says nothing about the tunnel."""
    try:
        p = subprocess.run(["ss", "-Htino", "state", "established", f"( dport = :{EDGE_PORT} )"],
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return parse_ss(p.stdout) if p.returncode == 0 else None


def parse_ss(text: str) -> list[dict]:
    out: list[dict] = []
    for line in text.splitlines():
        head = re.match(r"\s*(\d+)\s+(\d+)\s+(\S+):(\d+)\s+(\S+):(\d+)", line)
        if head:
            out.append({"waiting": int(head[2]), "port": int(head[4]), "edge": head[5].strip("[]"),
                        "backoff": 0, "resending": 0, "resent": 0, "heard_ms": None, "rtt_ms": None})
        if not out:
            continue
        c = out[-1]
        if m := re.search(r"\bbackoff:(\d+)", line):
            c["backoff"] = int(m[1])
        if m := re.search(r"\bretrans:(\d+)/(\d+)", line):
            c["resending"], c["resent"] = int(m[1]), int(m[2])
        if m := re.search(r"\blastrcv:(\d+)", line):
            c["heard_ms"] = int(m[1])
        if m := re.search(r"\brtt:([\d.]+)", line):
            c["rtt_ms"] = float(m[1])
    return out


def stuck(c: dict) -> bool:
    """Sent again at least twice in a row with no confirmation (each try doubles the wait)."""
    return c["backoff"] >= 2


def is_bad(conns: list[dict] | None, edges: list[str], gone: int) -> bool:
    if conns is None:
        return False
    if not conns:
        return bool(edges) and gone >= GONE_CHECKS      # had connections before, none for a while
    return sum(map(stuck, conns)) >= min(2, len(conns))


# =============================================================
# 📡 the way there, step by step
# =============================================================
def ping_step(host: str, ttl: int) -> dict:
    """Pings that may only go `ttl` steps: who answered, how many of PINGS, did they reach the host."""
    text = _run(["ping", "-n", "-c", str(PINGS), "-i", "0.3", "-W", "1", "-t", str(ttl), host], PINGS * 0.3 + 6)
    return parse_ping(text, ttl)


def parse_ping(text: str, ttl: int) -> dict:
    there = re.findall(r"bytes from ([\da-f.:]+): .*?time=([\d.]+)", text)
    on_way = re.findall(r"^From ([\da-f.:]+) .*Time to live exceeded", text, re.M)
    names = [h for h, _ in there] or on_way
    times = sorted(float(t) for _, t in there)
    return {"ttl": ttl, "who": Counter(names).most_common(1)[0][0] if names else "", "answered": len(names),
            "reached": bool(there), "ms": times[len(times) // 2] if times else None}


def path(host: str) -> list[dict]:
    """The steps to `host`, up to the first that is the host itself, or all when it never answers."""
    with ThreadPoolExecutor(MAX_HOPS) as pool:
        steps = list(pool.map(lambda t: ping_step(host, t), range(1, MAX_HOPS + 1)))
    end = next((i for i, s in enumerate(steps) if s["reached"]), None)
    if end is not None:
        return steps[:end + 1]
    while steps and not steps[-1]["answered"]:
        steps.pop()
    return steps


def path_text(host: str, steps: list[dict]) -> str:
    done = bool(steps) and steps[-1]["reached"]
    rows = [f"  to {host}: " + (f"answered {steps[-1]['answered']} of {PINGS}" if done else "NO ANSWER")]
    for s in steps:
        ms = f"  {s['ms']:.1f} ms" if s["ms"] is not None else ""
        rows.append(f"    {s['ttl']:>2}  {s['who'] or '(silent)':<16} {s['answered']:>2}/{PINGS}{ms}")
    return "\n".join(rows)


def conns_text(conns: list[dict] | None) -> str:
    if conns is None:
        return "  (couldn't read them)"
    return "\n".join(
        f"  {c['edge']:<16} port {c['port']}  {'STUCK' if stuck(c) else 'ok   '}  waiting {c['waiting']} B  "
        f"re-sent {c['resent']}  heard {(c['heard_ms'] or 0) / 1000:.0f} s ago  rtt {c['rtt_ms']} ms"
        for c in conns) or "  none open"


def round_text(title: str, conns: list[dict] | None, edges: list[str]) -> str:
    parts = [f"== {title}, {time.strftime('%F %T')}", "tunnel connections:", conns_text(conns), "way there:"]
    parts += [path_text(h, path(h)) for h in edges[:2] + TRACE_COMPARE]
    return "\n".join(parts) + "\n\n"


# =============================================================
# 📝 one recording
# =============================================================
def _append(file: str, text: str) -> None:
    os.makedirs(os.path.dirname(file), exist_ok=True)
    with open(file, "a", encoding="utf-8") as fh:
        fh.write(text)


def _tidy() -> None:
    files = sorted(f for f in os.listdir(TRACE_DIR) if re.fullmatch(r"\d{8}-\d{6}\.txt", f))
    for f in files[:-TRACE_KEEP]:
        os.remove(os.path.join(TRACE_DIR, f))


def pick_edges(conns: list[dict]) -> list[str]:
    """The Cloudflare addresses, first one from each network (they are in different cities)."""
    all_ = list(dict.fromkeys(c["edge"] for c in conns))
    firsts = list({e.rsplit(".", 1)[0]: e for e in reversed(all_)}.values())
    return sorted(firsts) + [e for e in all_ if e not in firsts]


async def record(conns: list[dict] | None, edges: list[str]) -> str:
    file = os.path.join(TRACE_DIR, time.strftime("%Y%m%d-%H%M%S.txt"))
    for n in range(TRACE_ROUNDS):
        if n:
            await asyncio.sleep(TRACE_GAP)
            conns = await asyncio.to_thread(connections)
        text = await asyncio.to_thread(round_text, f"round {n + 1} of {TRACE_ROUNDS}", conns, edges)
        await asyncio.to_thread(_append, file, text)
    until = time.monotonic() + WELL_WAIT
    while time.monotonic() < until:
        conns = await asyncio.to_thread(connections)
        if conns and not any(map(stuck, conns)):
            text = await asyncio.to_thread(round_text, "well again, to compare with", conns, edges)
            await asyncio.to_thread(_append, file, text)
            break
        await asyncio.sleep(TRACE_EVERY)
    else:
        await asyncio.to_thread(_append, file, f"== still not well after {WELL_WAIT // 60} minutes\n")
    await asyncio.to_thread(_tidy)
    return file


async def watch_job(context) -> None:
    global _last, _edges, _gone
    if _LOCK.locked():              # a recording still runs
        return
    async with _LOCK:
        conns = await asyncio.to_thread(connections)
        if conns is not None:
            _gone = 0 if conns else _gone + 1
        if is_bad(conns, _edges, _gone) and time.monotonic() - _last >= QUIET:
            _last = time.monotonic()
            print("[tunneltrace] the tunnel's connections are stuck or gone: recording")
            try:
                print(f"[tunneltrace] saved {await record(conns, _edges or pick_edges(conns or []))}")
            except OSError as e:
                print(f"[tunneltrace] couldn't save: {e}")
            if not await asyncio.to_thread(connections):
                _edges = []         # still down, perhaps switched off: one recording, until it has been up again
        elif conns:
            _edges = pick_edges(conns)


def register(app) -> None:
    if app.job_queue and ON:
        app.job_queue.run_repeating(watch_job, interval=TRACE_EVERY, first=60, name="tunneltrace",
                                    job_kwargs={"max_instances": 2, "misfire_grace_time": 30})
    print(f"✅ Tunnel recorder: {'on' if ON else 'off'}  ({TRACE_DIR})")
