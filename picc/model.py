"""The data the dashboard shows. Plain dataclasses, no I/O, so tests and demo mode can build them."""
from __future__ import annotations

from dataclasses import dataclass, field


# How a row should look: the UI turns these into colours.
OK, WARN, BAD, IDLE = "ok", "warn", "bad", "idle"


@dataclass
class Disk:
    mount: str
    used_kb: int
    size_kb: int

    @property
    def percent(self) -> float:
        return 100.0 * self.used_kb / self.size_kb if self.size_kb else 0.0


@dataclass
class Health:
    hostname: str = "?"
    cpu_percent: float | None = None   # None until two samples exist
    cores: int = 1
    load: tuple[float, float, float] = (0.0, 0.0, 0.0)
    mem_total_kb: int = 0
    mem_available_kb: int = 0
    temp_c: float | None = None
    uptime_s: float = 0.0
    disks: list[Disk] = field(default_factory=list)

    @property
    def mem_percent(self) -> float:
        if not self.mem_total_kb:
            return 0.0
        return 100.0 * (self.mem_total_kb - self.mem_available_kb) / self.mem_total_kb


@dataclass
class Container:
    name: str
    image: str
    state: str            # running / exited / restarting / paused / created / dead
    status: str           # docker's own words, e.g. "Up 3 hours (healthy)"
    ports: str = ""
    group: str = ""       # pi.group label: network / media / misc
    id: str = ""
    cpu: str = ""         # "0.50%" from docker stats, running containers only
    mem: str = ""         # "45MiB / 256MiB"

    @property
    def health(self) -> str:
        s = self.status.lower()
        if "(unhealthy)" in s:
            return "unhealthy"
        if "health: starting" in s:
            return "starting"
        if "(healthy)" in s:
            return "healthy"
        return ""

    @property
    def level(self) -> str:
        if self.state == "running":
            return {"unhealthy": BAD, "starting": WARN}.get(self.health, OK)
        if self.state in ("restarting", "paused", "created"):
            return WARN
        if self.state == "exited" and self.status.startswith("Exited (0)"):
            return IDLE       # finished cleanly (one-shot jobs like kometa)
        return BAD


@dataclass
class Service:
    unit: str
    load: str
    active: str           # active / inactive / failed / activating
    sub: str              # running / exited / dead / failed ...
    description: str
    custom: bool = False  # unit file lives in /etc/systemd/system (yours, not a package's)

    @property
    def name(self) -> str:
        return self.unit.removesuffix(".service")

    @property
    def level(self) -> str:
        if self.active == "failed":
            return BAD
        if self.active in ("activating", "deactivating", "reloading"):
            return WARN
        if self.active == "active":
            return OK
        return IDLE


@dataclass
class Job:
    """A scheduled job: a systemd timer or a cron line."""
    kind: str             # "timer" or "cron"
    name: str
    schedule: str         # plain English
    next_run: str = ""
    last_run: str = ""
    command: str = ""     # what runs: the service a timer starts, or the cron command
    source: str = ""      # where it's defined: unit file, crontab, /etc/cron.d/x
    user: str = ""
    custom: bool = True   # False for the OS's own housekeeping jobs
    failed: bool = False  # the last run failed (the timer's service is in "failed")
    raw: str = ""         # the cron expression as written, e.g. "0 3 * * 0"
    paused: bool = False  # timer stopped/disabled, or cron line paused by picc
    line: str = ""        # cron: the whole line exactly as it is in the crontab (to pause/resume it)

    @property
    def editable(self) -> bool:
        """picc can pause/resume it: a timer, or a line in a user's own crontab (not /etc files)."""
        return self.kind == "timer" or self.source.startswith("crontab of ")

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.source}:{self.name}:{self.schedule}:{self.command}"

    @property
    def level(self) -> str:
        if self.failed:
            return BAD
        if self.paused:
            return WARN
        return OK if self.custom else IDLE


@dataclass
class Listener:
    proto: str            # tcp / udp
    address: str          # 0.0.0.0, ::, 127.0.0.1 ...
    port: int
    process: str = ""     # "sshd", "docker-proxy" ...
    pid: int | None = None
    owner: str = ""       # container or systemd service that owns it, when known
    addresses: list[str] = field(default_factory=list)   # every address it listens on (one row per port)
    guessed: bool = False  # process worked out from the port and running programs, not read from the socket
    candidates: list[int] = field(default_factory=list)  # guessed with several pids: any could own it

    @property
    def key(self) -> str:
        return f"{self.proto}:{self.address}:{self.port}"

    @property
    def local_only(self) -> bool:
        a = self.address.split("%")[0]
        return a.startswith("127.") or a in ("::1", "localhost")

    @property
    def reach(self) -> str:
        return "this machine only" if self.local_only else "whole network"

    @property
    def level(self) -> str:
        return IDLE if self.local_only else OK


@dataclass
class Snapshot:
    """Everything the dashboard knows at one moment."""
    taken_at: float = 0.0
    health: Health = field(default_factory=Health)
    containers: list[Container] = field(default_factory=list)
    services: list[Service] = field(default_factory=list)
    jobs: list[Job] = field(default_factory=list)
    listeners: list[Listener] = field(default_factory=list)
    # section -> friendly reason it couldn't be read (e.g. docker not reachable)
    errors: dict[str, str] = field(default_factory=dict)
    # sections still being read: the first screen shows what's ready and fills in the rest
    loading: set[str] = field(default_factory=set)


# Ports people recognise, to label the Listeners tab.
KNOWN_PORTS = {
    22: "SSH",
    53: "DNS (Pi-hole)",
    80: "web",
    137: "Windows names (Samba)",
    138: "Windows browsing (Samba)",
    139: "file sharing, old SMB (Samba)",
    443: "web (https)",
    445: "file sharing (SMB)",
    631: "printing",
    1900: "DLNA discovery",
    5353: "mDNS (.local names)",
    5432: "Postgres (kagent-db)",
    6767: "Bazarr",
    7878: "Radarr",
    8053: "Pi-hole admin",
    8080: "qBittorrent",
    8096: "Jellyfin",
    8191: "FlareSolverr",
    8989: "Sonarr",
    9117: "Jackett",
    # cloudflared's stats page takes the first free port of 20241-20245
    20241: "Cloudflare Tunnel stats",
    20242: "Cloudflare Tunnel stats",
    20243: "Cloudflare Tunnel stats",
    20244: "Cloudflare Tunnel stats",
    20245: "Cloudflare Tunnel stats",
    32400: "Plex",
}

# Ports that belong to one program, so picc can name the owner without root (see parsers.guess_programs).
PORT_PROGRAMS = {
    22: ("sshd",),
    137: ("nmbd",),
    138: ("nmbd",),
    139: ("smbd",),
    445: ("smbd",),
    631: ("cupsd",),
    1900: ("minidlnad",),
    5353: ("avahi-daemon",),
    **{p: ("cloudflared",) for p in range(20241, 20246)},
}

# Programs people recognise, for ports that change every start (cloudflared, avahi) and aren't above.
# Names are as `ps`/`ss` show them: cut to 15 characters.
PROGRAM_NAMES = {
    "avahi-daemon": "mDNS (.local names)",
    "cloudflared": "Cloudflare Tunnel",
    "nmbd": "Windows names (Samba)",
    "smbd": "file sharing (Samba)",
    "sshd": "SSH",
    "cupsd": "printing",
    "pihole-FTL": "DNS (Pi-hole)",
    "jellyfin": "Jellyfin",
    "Plex Media Serv": "Plex",
    "minidlnad": "DLNA",
    "dhcpcd": "network address (DHCP)",
    "dhclient": "network address (DHCP)",
    "NetworkManager": "network",
    "chronyd": "clock sync",
    "systemd-timesyn": "clock sync",
    "systemd-resolve": "DNS cache",
    "tailscaled": "Tailscale",
    "rpcbind": "NFS (rpcbind)",
}


def what_is(l: Listener) -> str:
    """The "What it is" column: the port's well-known name, else the program's, else what ss called it."""
    return KNOWN_PORTS.get(l.port) or PROGRAM_NAMES.get(l.process, "") or l.process or "?"
