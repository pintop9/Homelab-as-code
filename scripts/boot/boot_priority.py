#!/usr/bin/env python3
"""After the Pi starts: Plex and Jellyfin first, the background apps with what is left of the CPU.

On 2026-12-25, after a power cut, all 23 containers started at once, the CPU was full for 6 minutes and
Jellyfin was ready 9:33 after power-on. Every container still starts at once here (nothing is held back, so
nothing can be left stopped): the ones outside FIRST and ESSENTIAL just get a small CPU weight until Plex and
Jellyfin are ready, or until GIVE_UP seconds after power-on. The weight is a systemd runtime property of the
container's own scope: it is never written to Docker's settings, and a reboot drops it.

It also writes when each container was up and ready, counted from power-on, to LOG_DIR/<time>.txt: the clock is
wrong early in a start and the journal is lost at the next one.

Runs as root from pi-boot-priority.service (scripts/install-fast-boot.sh). Only the standard library: the
installed copy in /usr/local/lib/pi-boot is what runs, never the file in the repo.
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time

FIRST = ("plex", "jellyfin")
ESSENTIAL = ("pihole", "gluetun", "cloudflared", "socket-proxy-ro")
LOW = 10            # the usual weights are 59 to 174 (cpu_shares 512 to 2048)
FRESH = 900         # started later than this after power-on: Docker was restarted by hand, nothing to do
GIVE_UP = 720       # seconds after power-on: the background apps get their share back whatever happens
WATCH_FOR = 900     # seconds after power-on: how long the times are followed
EVERY = 10
KEEP = 20           # logs kept
LOG_DIR = os.environ.get("PI_BOOT_LOGS", "/var/log/pi-boot")
CGROUP = os.environ.get("PI_BOOT_CGROUP", "/sys/fs/cgroup/system.slice")


def uptime() -> float:
    with open(os.environ.get("PI_BOOT_UPTIME", "/proc/uptime")) as fh:
        return float(fh.read().split()[0])


def run(*cmd: str) -> tuple[int, str]:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        return p.returncode, p.stdout
    except (OSError, subprocess.TimeoutExpired):
        return 1, ""


def containers() -> dict[str, tuple[str, str]] | None:
    """name -> (full id, status words) of the running ones; None when Docker doesn't answer."""
    rc, out = run("docker", "ps", "--no-trunc", "--format", "{{.ID}}\t{{.Names}}\t{{.Status}}")
    if rc != 0:
        return None
    rows = (ln.split("\t") for ln in out.splitlines())
    return {r[1]: (r[0], r[2]) for r in rows if len(r) == 3}


def ready(status: str) -> bool:
    """Healthy, or running with no health check of its own."""
    return status.startswith("Up") and ("(healthy)" in status or "(" not in status)


def installed(names: tuple[str, ...]) -> list[str]:
    """Those of `names` that run or are about to. One that is stopped, or isn't on this Pi, is not waited for."""
    got = []
    for n in names:
        rc, out = run("docker", "inspect", "-f", "{{.HostConfig.RestartPolicy.Name}} {{.State.Status}}", n)
        policy, _, state = out.strip().partition(" ")
        if rc == 0 and (state in ("running", "restarting") or policy in ("always", "unless-stopped") and state != "exited"):
            got.append(n)
    return got


def weight_of(cid: str) -> int | None:
    try:
        with open(f"{CGROUP}/docker-{cid}.scope/cpu.weight") as fh:
            return int(fh.read())
    except (OSError, ValueError):
        return None


def set_weight(cid: str, weight: int) -> bool:
    return run("systemctl", "set-property", "--runtime", f"docker-{cid}.scope", f"CPUWeight={weight}")[0] == 0


class Boot:
    def __init__(self) -> None:
        self.waited: list[str] | None = None   # known once Docker answers
        self.lowered: dict[str, int] = {}      # container id -> its own weight
        self.up: dict[str, float] = {}
        self.ready: dict[str, float] = {}
        self.over = False

    def tick(self, now: float) -> None:
        seen = containers()
        if seen is None:        # Docker is (re)starting: only the time limit counts
            if now >= GIVE_UP:
                self.restore()
            return
        if self.waited is None:
            self.waited = installed(FIRST)
        for name, (_, status) in seen.items():
            self.up.setdefault(name, now)
            if ready(status):
                self.ready.setdefault(name, now)
        if self.over or now >= GIVE_UP or all(n in self.ready for n in self.waited):
            self.restore()      # again on later ticks too: a container that was just restarting is caught then
            return
        for name, (cid, _) in seen.items():
            if name in FIRST + ESSENTIAL:
                continue
            own = weight_of(cid)        # back at its own weight when the container restarted meanwhile
            if own is not None and own > LOW and set_weight(cid, LOW):
                self.lowered[cid] = own

    def restore(self) -> None:
        """Every lowered container gets its own weight back."""
        self.over = True
        for cid, own in self.lowered.items():
            if weight_of(cid) == LOW:
                set_weight(cid, own)

    def report(self) -> str:
        def at(s: float | None) -> str:
            return f"{int(s) // 60}:{int(s) % 60:02d}" if s is not None else "-"
        rows = [f"{'container':<18}{'up':>7}{'ready':>8}   (min:s after power-on)"]
        for n in sorted(self.up, key=lambda n: self.ready.get(n, 1e9)):
            rows.append(f"{n:<18}{at(self.up[n]):>7}{at(self.ready.get(n)):>8}")
        return "\n".join(rows) + "\n"


def save(path: str, text: str) -> None:
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(path + ".tmp", "w") as fh:
            fh.write(text)
        os.replace(path + ".tmp", path)
        logs = sorted(f for f in os.listdir(LOG_DIR) if f.startswith("start-"))
        for old in logs[:-KEEP]:
            os.remove(os.path.join(LOG_DIR, old))
    except OSError as e:
        print(f"couldn't write {path}: {e}", file=sys.stderr)


def main() -> int:
    if uptime() > FRESH:
        print("the Pi started a while ago: nothing to do")
        return 0
    boot = Boot()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))      # finally: gives the weights back
    try:
        while (now := uptime()) < WATCH_FOR:
            boot.tick(now)
            if boot.over and boot.up and set(boot.up) <= set(boot.ready):
                break
            time.sleep(EVERY)
    finally:
        boot.restore()
        save(os.path.join(LOG_DIR, time.strftime("start-%Y%m%d-%H%M%S.txt")), boot.report())
    print(boot.report())
    return 0


if __name__ == "__main__":
    sys.exit(main())
