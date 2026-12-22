"""Made-up data shaped like the real Pi, for `picc --demo` and for tests. Runs anywhere."""
from __future__ import annotations

import copy
import random
import threading
import time

from .actions import Action
from .model import Container, Disk, Health, Job, Listener, Service, Snapshot
from .source import Result, job_summary, listener_summary

GB = 1024 * 1024  # in KB


class DemoSource:
    label = "demo data"

    me = "pi"
    is_root = False

    def __init__(self, seed: int | None = None):
        self._rand = random.Random(seed)
        self._state = self._fresh()
        self.performed: list[Action] = []      # for tests: what was run

    def snapshot(self, on_partial=None) -> Snapshot:
        """The demo machine, with a little movement in the numbers."""
        r = self._rand
        snap = copy.deepcopy(self._state)
        snap.taken_at = time.time()
        h = snap.health
        h.cpu_percent = r.uniform(8, 35)
        h.load = (round(r.uniform(0.3, 1.4), 2), 0.9, 0.8)
        h.mem_available_kb = int(r.uniform(2.5, 3.5) * GB)
        h.temp_c = r.uniform(48, 61)
        for c in snap.containers:
            c.cpu = f"{r.uniform(0, 4):.2f}%" if c.state == "running" else ""
        return snap

    def perform(self, a: Action) -> Result:
        """Pretend to do it: change the demo machine the way the real command would."""
        self.performed.append(a)
        st = self._state
        for c in st.containers:
            if c.name == a.target:
                if a.id in ("start", "restart"):
                    c.state, c.status = "running", "Up 1 second"
                    if c.mem == "":
                        c.mem = "50MiB / 512MiB"
                elif a.id == "stop":
                    c.state, c.status = "exited", "Exited (0) 1 second ago"
        for sv in st.services:
            if sv.name == a.target:
                if a.id in ("start", "restart"):
                    sv.active, sv.sub = "active", "running"
                elif a.id == "stop":
                    sv.active, sv.sub = "inactive", "dead"
                elif a.id == "reset":
                    sv.active, sv.sub = "inactive", "dead"
        for j in st.jobs:
            if j.name == a.target and a.id in ("pause", "resume"):
                j.paused = a.id == "pause"
                j.next_run = "paused" if j.paused else "in 5min"
        return Result(0, "")

    def follow(self, a: Action):
        return _FakeFollow(a.target)

    def _fresh(self) -> Snapshot:
        r = self._rand
        h = Health(
            hostname="raspberrypi (demo)", cpu_percent=r.uniform(8, 35), cores=4,
            load=(round(r.uniform(0.3, 1.4), 2), 0.9, 0.8),
            mem_total_kb=8 * GB, mem_available_kb=int(r.uniform(2.5, 3.5) * GB),
            temp_c=r.uniform(48, 61), uptime_s=9 * 86400 + 4 * 3600,
            disks=[Disk("/", 18 * GB, 58 * GB), Disk("/mnt/HDD", 1650 * GB, 1830 * GB),
                   Disk("/storage", 5200 * GB, 7300 * GB)],
        )
        def c(name, image, group, state="running", status="Up 3 days", ports="", cpu=None, mem=""):
            return Container(name=name, image=image, state=state, status=status, ports=ports, group=group,
                             id=f"{abs(hash(name)) % 16**12:012x}",
                             cpu=cpu if cpu is not None else (f"{r.uniform(0, 4):.2f}%" if state == "running" else ""),
                             mem=mem)
        containers = [
            c("gluetun", "qmcgaw/gluetun", "network", status="Up 3 days (healthy)",
              ports="0.0.0.0:8080->8080/tcp, 0.0.0.0:9117->9117/tcp, 0.0.0.0:8191->8191/tcp", mem="38MiB / 256MiB"),
            c("pihole", "pihole/pihole:latest", "network", status="Up 3 days (healthy)",
              ports="0.0.0.0:53->53/tcp, 0.0.0.0:53->53/udp, 0.0.0.0:8053->8053/tcp", mem="61MiB / 256MiB"),
            c("cloudflared", "cloudflare/cloudflared", "network", mem="18MiB / 128MiB"),
            c("plex", "linuxserver/plex:latest", "media", mem="412MiB / 2GiB"),
            c("jellyfin", "jellyfin/jellyfin", "media", status="Up 3 days (unhealthy)", mem="530MiB / 2GiB"),
            c("kometa", "kometateam/kometa", "media", state="exited", status="Exited (0) 5 hours ago"),
            c("qbittorrent", "linuxserver/qbittorrent", "misc", mem="190MiB / 1GiB"),
            c("jackett", "linuxserver/jackett", "misc", mem="120MiB / 512MiB"),
            c("flaresolverr", "flaresolverr/flaresolverr", "misc", state="restarting",
              status="Restarting (1) 12 seconds ago"),
            c("sonarr", "linuxserver/sonarr", "misc", ports="0.0.0.0:8989->8989/tcp", mem="160MiB / 512MiB"),
            c("radarr", "linuxserver/radarr", "misc", ports="0.0.0.0:7878->7878/tcp", mem="150MiB / 512MiB"),
            c("bazarr", "linuxserver/bazarr", "misc", ports="0.0.0.0:6767->6767/tcp", mem="110MiB / 512MiB"),
            c("watchtower", "containrrr/watchtower", "misc", mem="12MiB / 64MiB"),
        ]
        services = [
            Service("gsbot.service", "loaded", "active", "running", "GS Telegram bot", custom=True),
            Service("docker.service", "loaded", "active", "running", "Docker Application Container Engine"),
            Service("containerd.service", "loaded", "active", "running", "containerd container runtime"),
            Service("ssh.service", "loaded", "active", "running", "OpenBSD Secure Shell server"),
            Service("cron.service", "loaded", "active", "running", "Regular background program processing daemon"),
            Service("NetworkManager.service", "loaded", "active", "running", "Network Manager"),
            Service("seedbox-sync.service", "loaded", "failed", "failed", "Seedbox sync", custom=True),
            Service("pi-github-webhook.service", "loaded", "active", "running",
                    "Authenticated GitHub push webhook receiver for Pi deployment", custom=True),
            Service("mergerfs-storage.service", "loaded", "active", "exited", "mergerfs pools under /storage", custom=True),
            Service("bluetooth.service", "loaded", "inactive", "dead", "Bluetooth service"),
            Service("cups.service", "loaded", "active", "running", "CUPS Scheduler"),
            Service("avahi-daemon.service", "loaded", "active", "running", "Avahi mDNS/DNS-SD Stack"),
            Service("systemd-journald.service", "loaded", "active", "running", "Journal Service"),
            Service("systemd-timesyncd.service", "loaded", "active", "running", "Network Time Synchronization"),
        ]
        jobs = [
            Job("timer", "seedbox-sync", "every 10min, 5min after boot", "in 7min", "3min ago",
                "seedbox-sync.service", "/etc/systemd/system/seedbox-sync.timer", "root", failed=True),
            Job("cron", "pi-weekly-maintenance.sh", "every Sunday at 03:00", command=
                "/bin/bash /home/pi/Drive/scripts/pi-weekly-maintenance.sh >> /opt/logs/weekly-maintenance.log 2>&1",
                source="crontab of root", user="root", raw="0 3 * * 0",
                line="0 3 * * 0 /bin/bash /home/pi/Drive/scripts/pi-weekly-maintenance.sh >> /opt/logs/weekly-maintenance.log 2>&1"),
            Job("timer", "apt-daily", "every day at 06:00", "in 7h", "17h ago", "apt-daily.service",
                "/lib/systemd/system/apt-daily.timer", "root", custom=False),
            Job("timer", "logrotate", "every day at 00:00", "in 1h", "23h ago", "logrotate.service",
                "/lib/systemd/system/logrotate.timer", "root", custom=False),
            Job("timer", "fstrim", "every Monday at 00:00", "in 4 days", "2 days ago", "fstrim.service",
                "/lib/systemd/system/fstrim.timer", "root", custom=False),
            Job("cron", "man-db", "daily (run-parts)", command="/etc/cron.daily/man-db",
                source="/etc/cron.daily", user="root", custom=False),
        ]
        listeners = [
            Listener("tcp", "0.0.0.0", 22, "sshd", 611, "ssh"),
            Listener("tcp", "0.0.0.0", 53, owner="pihole"),
            Listener("udp", "0.0.0.0", 53, owner="pihole"),
            Listener("udp", "0.0.0.0", 5353, "avahi-daemon", 402, "avahi-daemon"),
            Listener("udp", "0.0.0.0", 42219, "avahi-daemon", 402, "avahi-daemon", guessed=True),
            Listener("udp", "0.0.0.0", 137, "nmbd", 1007, "nmbd",
                     addresses=["0.0.0.0", "192.168.1.3", "172.17.0.1", "172.18.0.1"]),
            Listener("udp", "0.0.0.0", 138, "nmbd", 1007, "nmbd",
                     addresses=["0.0.0.0", "192.168.1.3", "172.17.0.1", "172.18.0.1"]),
            Listener("tcp", "0.0.0.0", 139, "smbd", 1022, "smbd"),
            Listener("tcp", "0.0.0.0", 20241, "cloudflared", 1688, "cloudflared"),
            Listener("udp", "0.0.0.0", 38034, "cloudflared", 1688, "cloudflared", guessed=True),
            Listener("tcp", "0.0.0.0", 6767, owner="bazarr"),
            Listener("tcp", "0.0.0.0", 7878, owner="radarr"),
            Listener("tcp", "0.0.0.0", 8053, owner="pihole"),
            Listener("tcp", "0.0.0.0", 8080, owner="gluetun"),
            Listener("tcp", "0.0.0.0", 8096, "jellyfin", 2210, "jellyfin"),
            Listener("tcp", "0.0.0.0", 8191, owner="gluetun"),
            Listener("tcp", "0.0.0.0", 8989, owner="sonarr"),
            Listener("tcp", "0.0.0.0", 9117, owner="gluetun"),
            Listener("tcp", "0.0.0.0", 32400, "Plex Media Server", 1880, "plex"),
            Listener("tcp", "127.0.0.1", 32401, "Plex Media Server", 1880, "plex"),
            Listener("tcp", "127.0.0.1", 631, "cupsd", 512, "cups"),
        ]
        listeners.sort(key=lambda l: (l.port, l.proto))
        return Snapshot(taken_at=time.time(), health=h, containers=containers, services=services,
                        jobs=jobs, listeners=listeners)

    def details(self, kind: str, obj) -> str:
        if kind == "container":
            return (f"{obj.name}  ({obj.image})\n{obj.status}\nPorts: {obj.ports or 'none published'}\n"
                    "Restart policy: unless-stopped\nRestarted: 0 times\n\n── last log lines ──\n"
                    "(demo mode: no real logs)")
        if kind == "service":
            return (f"● {obj.unit} - {obj.description}\n     Loaded: loaded\n"
                    f"     Active: {obj.active} ({obj.sub})\n\n(demo mode: no real journal)")
        if kind == "job":
            return job_summary(obj)
        if kind == "listener":
            return listener_summary(obj)
        return ""


class _FakeFollow:
    """Looks enough like subprocess.Popen for the log viewer: made-up lines, one every half second."""

    def __init__(self, name: str):
        self._stop = threading.Event()
        self.stdout = self._lines(name)
        self.returncode = None

    def _lines(self, name: str):
        n = 0
        while not self._stop.is_set():
            n += 1
            yield f"{time.strftime('%H:%M:%S')} {name}[demo]: line {n}, all quiet (demo mode, not real logs)\n"
            self._stop.wait(0.5)

    def terminate(self) -> None:
        self._stop.set()

    def kill(self) -> None:
        self._stop.set()

    def wait(self, timeout=None) -> int:
        return 0
