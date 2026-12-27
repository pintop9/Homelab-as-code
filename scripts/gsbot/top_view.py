"""
📈 top_view.py — what is using the Pi right now, in plain words  (/top)
=================================================================
`ps %CPU` is a process's AVERAGE since it started, so a container that was busy an
hour ago still looks busy. This measures LIVE: it reads /proc twice, SAMPLE_S seconds
apart, and shows

  • a one-line verdict (relaxed / busy / overloaded), whole-Pi CPU, RAM, temperature
  • apps, not processes: everything in a container is summed under its name
    (🎬 Jellyfin, ⬇️ qBittorrent …), Pi programs get friendly names (🤖 Telegram bot …)
  • CPU as a share of the WHOLE Pi (all cores = 100%), RAM in MB/GB

Blocking (~2 s): call render() through asyncio.to_thread. Read-only, no sudo.
"""
from __future__ import annotations

import html
import os
import re
import subprocess
import time

SAMPLE_S = 2.0
CORES = os.cpu_count() or 4
CLK = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
PAGE = os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096

# container name → what to call it
CONTAINERS = {
    "plex": "🎬 Plex", "jellyfin": "🎬 Jellyfin", "qbittorrent": "⬇️ qBittorrent (downloads)",
    "gluetun": "🛡 VPN (gluetun)", "sonarr": "📺 Sonarr (TV)", "radarr": "🎞 Radarr (movies)",
    "bazarr": "💬 Bazarr (subtitles)", "jackett": "🔎 Jackett (search)", "flaresolverr": "🧩 FlareSolverr",
    "kometa": "🗂 Kometa (Plex collections)",
    "grafana": "📈 Grafana", "victoriametrics": "📈 VictoriaMetrics (history)",
    "node-exporter": "📈 node-exporter", "docker-stats": "📈 Container stats",
    "socket-proxy-ro": "🔒 Docker proxy (read-only)", "ci-runners": "📈 CI runners (GitHub)",
    "pihole": "🚫 Pi-hole (ad blocking)", "cloudflared": "🌐 Cloudflare tunnel",
    "kagent-db": "🧠 Hermes memory (database)",
}
# Pi programs (matched on the command line) → what to call them
HOST = [
    (r"gsbot2\.py", "🤖 Telegram bot"),
    (r"(^|/)claude( |$)|claude_agent_sdk", "🧠 Claude Code (/claude)"),
    (r"(^|/)(dockerd|containerd|containerd-shim|docker-proxy|runc)\b", "🐳 Docker"),
    (r"mergerfs", "🗄 Drive pool (mergerfs)"),
    (r"mount\.ntfs|ntfs-3g", "💽 HDD driver (NTFS)"),
    (r"(^|/)sshd", "🔐 SSH"),
    (r"systemd-journal|rsyslog", "📜 System logs"),
    (r"^\[?kworker|^\[?ksoftirq|^\[?kswapd|^\[?jbd2|^\[?usb-storage|^\[?irq/", "🐧 Linux kernel"),
    (r"(^|/)(python3?|bash|sh) .*(picc|safe-update|pi-deploy)", "🧰 Pi scripts"),
]


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return ""


def _cpu_total() -> tuple[int, int]:
    """(busy, total) jiffies for the whole machine."""
    f = [int(x) for x in _read("/proc/stat").split("\n", 1)[0].split()[1:]]
    idle = f[3] + (f[4] if len(f) > 4 else 0)
    return sum(f) - idle, sum(f)


def _procs() -> dict[int, tuple[int, int]]:
    """{pid: (cpu jiffies, rss bytes)}"""
    out = {}
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        st = _read(f"/proc/{d}/stat")
        if not st:
            continue
        rest = st.rsplit(")", 1)[-1].split()
        try:
            out[int(d)] = (int(rest[11]) + int(rest[12]), int(rest[21]) * PAGE)
        except (IndexError, ValueError):
            continue
    return out


def _containers() -> dict[str, str]:
    """{12-char container id: name}"""
    try:
        r = subprocess.run(["docker", "ps", "--no-trunc", "--format", "{{.ID}} {{.Names}}"],
                           capture_output=True, text=True, timeout=10)
        return {line.split()[0][:12]: line.split()[1] for line in r.stdout.splitlines() if " " in line}
    except Exception:  # noqa: BLE001 — no docker access: everything shows as a Pi program
        return {}


_CID = re.compile(r"(?:docker[-/]|/docker/)([0-9a-f]{64})")


def _owner(pid: int, ids: dict[str, str]) -> str:
    """Friendly name of the app this process belongs to."""
    m = _CID.search(_read(f"/proc/{pid}/cgroup"))
    if m:
        name = ids.get(m.group(1)[:12], "")
        return CONTAINERS.get(name, f"📦 {name}" if name else "📦 a container")
    cmd = _read(f"/proc/{pid}/cmdline").replace("\x00", " ").strip()
    if not cmd:                                   # kernel threads have no command line
        cmd = "[" + _read(f"/proc/{pid}/comm").strip() + "]"
    for rx, label in HOST:
        if re.search(rx, cmd):
            return label
    comm = _read(f"/proc/{pid}/comm").strip() or "?"
    return f"⚙️ {comm}"


def _mb(b: float) -> str:
    return f"{b / 2**30:.1f} GB" if b >= 2**30 else f"{b / 2**20:.0f} MB"


def _bar(pct: float, width: int = 10) -> str:
    n = max(0, min(width, round(pct / 100 * width)))
    return "▰" * n + "▱" * (width - n)


def _temp() -> float | None:
    t = _read("/sys/class/thermal/thermal_zone0/temp").strip()
    return int(t) / 1000 if t.isdigit() else None


def measure(sample_s: float = SAMPLE_S) -> dict:
    """Blocking. Live usage per app over sample_s seconds."""
    ids = _containers()
    b1, t1 = _cpu_total()
    p1 = _procs()
    time.sleep(sample_s)
    b2, t2 = _cpu_total()
    p2 = _procs()
    total_j = max(1, t2 - t1)                    # all cores' jiffies in the window
    apps: dict[str, dict] = {}
    for pid, (cpu2, rss) in p2.items():
        cpu1 = p1.get(pid, (cpu2, 0))[0]
        name = _owner(pid, ids)
        a = apps.setdefault(name, {"cpu": 0.0, "ram": 0, "n": 0})
        a["cpu"] += max(0, cpu2 - cpu1) / total_j * 100   # share of the WHOLE Pi
        a["ram"] += rss
        a["n"] += 1
    mem = dict(re.findall(r"^(\w+):\s+(\d+) kB", _read("/proc/meminfo"), re.M))
    kb = lambda k: int(mem.get(k, 0)) * 1024
    return {"cpu": (b2 - b1) / total_j * 100, "apps": apps,
            "ram_total": kb("MemTotal"), "ram_avail": kb("MemAvailable"),
            "swap_used": kb("SwapTotal") - kb("SwapFree"), "temp": _temp(),
            "load": os.getloadavg()[0], "sample": sample_s}


def verdict(cpu: float, ram_pct: float, temp: float | None) -> str:
    if cpu >= 85 or ram_pct >= 92 or (temp or 0) >= 80:
        return "🔴 <b>The Pi is overloaded</b> — things will feel slow"
    if cpu >= 50 or ram_pct >= 80 or (temp or 0) >= 70:
        return "🟠 <b>The Pi is busy</b> — fine, but not much room left"
    return "🟢 <b>The Pi is relaxed</b>"


def render(data: dict | None = None, top_n: int = 6) -> str:
    d = data or measure()
    used = d["ram_total"] - d["ram_avail"]
    ram_pct = used / d["ram_total"] * 100 if d["ram_total"] else 0
    lines = ["📈 <b>What's using the Pi right now</b>", verdict(d["cpu"], ram_pct, d["temp"]), "",
             f"🔥 CPU  <code>{_bar(d['cpu'])}</code> <b>{d['cpu']:.0f}%</b> of the whole Pi",
             f"🧠 RAM  <code>{_bar(ram_pct)}</code> <b>{_mb(used)}</b> of {_mb(d['ram_total'])} ({ram_pct:.0f}%)"]
    extra = []
    if d["temp"] is not None:
        extra.append(f"🌡 {d['temp']:.0f}°C")
    if d["swap_used"] > 50 * 2**20:
        extra.append(f"💤 {_mb(d['swap_used'])} moved to swap")
    if extra:
        lines.append("   " + " · ".join(extra))

    apps = d["apps"]
    by_cpu = sorted(apps.items(), key=lambda kv: -kv[1]["cpu"])
    busy = [(n, a) for n, a in by_cpu if a["cpu"] >= 0.5][:top_n]
    lines += ["", f"<b>🔥 Busiest right now</b> <i>(last {d['sample']:.0f} s)</i>"]
    if busy:
        lines += [f"  {html.escape(n)} — <b>{a['cpu']:.0f}%</b>" for n, a in busy]
    else:
        lines.append("  <i>Nothing is working hard. Everything is idle.</i>")

    by_ram = sorted(apps.items(), key=lambda kv: -kv[1]["ram"])[:top_n]
    lines += ["", "<b>🧠 Using the most memory</b>"]
    lines += [f"  {html.escape(n)} — <b>{_mb(a['ram'])}</b>" for n, a in by_ram]

    lines += ["", f"<i>CPU % = share of the whole Pi ({CORES} cores = 100%), measured live, not an "
                  "average since start. Apps include everything running inside their container.</i>"]
    return "\n".join(lines)
