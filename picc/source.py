"""Where the data comes from. LiveSource reads this machine with ordinary commands, and runs the
actions you confirm on screen (see actions.py).

Every command is a shell string going through a Runner, so a later version can run the same
commands on the Pi over SSH from the PC without changing anything else.
"""
from __future__ import annotations

import getpass
import os
import copy
import shlex
import subprocess
import time
from pathlib import Path
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from typing import Callable

from . import parsers as P
from .actions import Action
from .model import Job, Listener, Snapshot


@dataclass
class Result:
    rc: int
    out: str
    err: str = ""


TIMED_OUT = 124   # same code as coreutils' `timeout`


def _env() -> dict[str, str]:
    return dict(os.environ, LC_ALL="C.UTF-8", SYSTEMD_PAGER="", SYSTEMD_COLORS="0", PAGER="cat")


class LocalRunner:
    """Runs a command on this machine."""
    label = "this machine"

    def run(self, cmd: str, timeout: float = 15, input: str | None = None) -> Result:
        try:
            p = subprocess.run(["sh", "-c", cmd], capture_output=True, text=True, input=input,
                               stdin=None if input is not None else subprocess.DEVNULL,
                               timeout=timeout, env=_env(), errors="replace")
            return Result(p.returncode, p.stdout, p.stderr)
        except subprocess.TimeoutExpired:
            return Result(TIMED_OUT, "", f"timed out after {timeout:.0f}s")
        except OSError as e:
            return Result(127, "", str(e))

    def follow(self, cmd: str) -> subprocess.Popen:
        """Start a long-running command (live logs) and hand back its output stream."""
        return subprocess.Popen(["sh", "-c", cmd], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, text=True, errors="replace", bufsize=1,
                                env=_env(), start_new_session=True)


S = P.SEP
HEALTH_SCRIPT = (
    f"cat /proc/loadavg; echo {S}; cat /proc/meminfo; echo {S}; head -n1 /proc/stat; echo {S}; "
    f"cat /proc/uptime; echo {S}; cat /sys/class/thermal/thermal_zone*/temp 2>/dev/null; echo {S}; "
    "df -P -k -x tmpfs -x devtmpfs -x overlay -x squashfs -x efivarfs 2>/dev/null; "
    f"echo {S}; nproc; echo {S}; hostname"
)

CRON_SCRIPT = (
    'me=$(id -un); echo "##SRC user $me"; crontab -l 2>/dev/null; '
    'if [ "$(id -u)" != 0 ] && [ "$PICC_SUDO" = 1 ]; then echo "##SRC user root"; sudo -n crontab -l 2>/dev/null; fi; '
    'for f in /etc/crontab /etc/cron.d/*; do [ -f "$f" ] && echo "##SRC file $f" && cat "$f" 2>/dev/null; done; '
    'for d in hourly daily weekly monthly; do [ -d /etc/cron.$d ] || continue; echo "##SRC parts $d"; '
    'for f in /etc/cron.$d/*; do [ -f "$f" ] && basename "$f"; done; done'
)

# Services worth showing even when they aren't yours: the ones the stack depends on.
KEY_SERVICES = {
    "docker", "containerd", "ssh", "sshd", "cron", "NetworkManager", "dhcpcd", "systemd-networkd",
    "systemd-resolved", "systemd-timesyncd", "smbd", "nmbd", "nfs-server", "tailscaled",
    "cloudflared", "pihole-FTL", "avahi-daemon", "wsl-pro",
}


def friendly_error(what: str, r: Result) -> str:
    if r.rc == TIMED_OUT:
        return f"{what} didn't answer in time ({r.err}). It retries on the next refresh."
    msg = (r.err or r.out).strip().splitlines()
    first = msg[0] if msg else f"exit code {r.rc}"
    low = (r.err or "").lower()
    if what == "docker":
        if r.rc == 127 or "not found" in low:
            return "Docker isn't installed on this machine."
        if "permission denied" in low:
            return ("Your user isn't in the docker group, so it can't talk to Docker. "
                    "Fix: sudo usermod -aG docker $USER, then log out and back in.")
        if "cannot connect" in low or "is the docker daemon running" in low or "failed to connect" in low:
            return "Docker isn't running. Check it in the Services tab (docker)."
    if what == "systemd" and ("not been booted with systemd" in low or "failed to connect to bus" in low):
        return "systemd isn't running here, so there are no services or timers to show."
    if what == "ss" and (r.rc == 127 or "not found" in low):
        return "The 'ss' tool is missing. Install it with: sudo apt install iproute2"
    return f"Couldn't read {what}: {first}"


class LiveSource:
    """Reads this machine. Nothing here changes anything.

    timeout: seconds each read may take. A busy Pi can be slow, so a read that runs out of time
    doesn't blank its tab: the tab keeps the last good data and says how old it is."""

    def __init__(self, runner: LocalRunner | None = None, timeout: float = 20.0):
        self.runner = runner or LocalRunner()
        self.timeout = timeout
        self._who: tuple[str, bool] | None = None
        self._good: dict[str, tuple[object, float]] = {}   # section -> (last good data, when)
        self._prev_cpu: tuple[int, int] | None = None
        self._sudo: bool | None = None
        self._pool = ThreadPoolExecutor(max_workers=12)
        self._rounds = 0
        self._stats_out = ""        # docker stats is slow and costs CPU: refresh it every 3rd round
        self._stats_fut: Future | None = None

    @property
    def label(self) -> str:
        return self.runner.label

    def _whoami(self) -> tuple[str, bool]:
        """Who picc acts as on the machine it reads: you here, or your user on the Pi over SSH."""
        if self._who is None:
            if isinstance(self.runner, LocalRunner):
                self._who = (getpass.getuser(), os.geteuid() == 0)
            else:
                r = self.runner.run("id -un; id -u", timeout=10)
                lines = r.out.split()
                if r.rc != 0 or len(lines) < 2:
                    return ("", False)      # not reachable yet: ask again next time
                self._who = (lines[0], lines[1] == "0")
        return self._who

    @property
    def me(self) -> str:
        return self._whoami()[0]

    @property
    def is_root(self) -> bool:
        return self._whoami()[1]

    def _can_sudo(self) -> bool:
        """Passwordless sudo lets us see every port's process and root's crontab. Asked once, quietly."""
        if self._sudo is None:
            if self.is_root:
                self._sudo = False          # already root: no sudo needed
            else:
                self._sudo = self.runner.run("sudo -n true 2>/dev/null", timeout=5).rc == 0
        return self._sudo

    def _run(self, cmd: str, timeout: float | None = None) -> Result:
        return self.runner.run(cmd, timeout or self.timeout)

    # which reads each tab needs (listeners also need containers, to name ports a container publishes)
    SECTIONS = {
        "health": ("health",),
        "containers": ("ps",),
        "services": ("units", "unit_paths"),
        "jobs": ("timers", "timer_meta", "cron", "units"),
        "listeners": ("ss", "sockets", "ps"),
    }

    def snapshot(self, on_partial: Callable[[Snapshot], None] | None = None) -> Snapshot:
        """Read everything once. On the first read, on_partial gets a snapshot each time another tab's
        data is in, so the screen fills in as reads finish instead of waiting for the slowest one."""
        sudo = self._can_sudo()
        ss_cmd = "sudo -n ss -tulpnH" if sudo else "ss -tulpnH"
        first = self._rounds == 0
        self._docker_stats()
        self._rounds += 1
        cmds = {
            "health": HEALTH_SCRIPT,
            "ps": "docker ps -a --format '{{json .}}'",
            "units": "systemctl list-units --type=service --all --no-legend --plain --no-pager",
            "unit_paths": "systemctl show '*.service' -p Id,FragmentPath --no-pager",
            # JSON when this systemd has it (exact timestamps), else the text table
            "timers": ("systemctl list-timers --all --no-pager --output=json 2>/dev/null "
                       "|| systemctl list-timers --all --no-pager"),
            # loaded timers, plus every timer unit file by name so paused (unloaded) ones show too
            "timer_meta": ("systemctl show '*.timer' $(systemctl list-unit-files --type=timer --no-legend "
                           "--no-pager 2>/dev/null | awk '{print $1}') "
                           "-p Id,Unit,FragmentPath,TimersCalendar,TimersMonotonic,ActiveState,UnitFileState "
                           "--no-pager"),
            "cron": ("PICC_SUDO=1 " if sudo else "") + CRON_SCRIPT,
            "ss": ss_cmd,
        }
        if not sudo and not self.is_root:
            cmds["sockets"] = P.SOCKETS_SCRIPT     # names the ports ss can't (no root), see guess_programs
        futs = {self._pool.submit(self._run, c, self.timeout): k for k, c in cmds.items()}
        res: dict[str, Result] = {}
        snap = Snapshot(taken_at=time.time())
        done: set[str] = set()
        for f in as_completed(futs):
            res[futs[f]] = f.result()
            ready = [s for s, keys in self.SECTIONS.items()
                     if s not in done and all(k in res or k not in cmds for k in keys)]
            for section in ready:
                getattr(self, "_read_" + section)(snap, res)
                done.add(section)
            if first and on_partial and ready and len(res) < len(futs):
                part = copy.copy(snap)
                part.errors = dict(snap.errors)
                part.loading = set(self.SECTIONS) - done
                on_partial(part)
        self._keep_last_good(snap, res)
        return snap

    def _docker_stats(self) -> None:
        """docker stats samples for a couple of seconds by design and costs CPU, so it runs in the
        background every 3rd round and no read waits for it: its numbers show from the next refresh."""
        f = self._stats_fut
        if f is not None and f.done():
            r = f.result()
            if r.rc == 0:
                self._stats_out = r.out
            self._stats_fut = f = None
        if f is None and self._rounds % 3 == 0:
            slow = max(30.0, self.timeout * 1.5)
            self._stats_fut = self._pool.submit(
                self._run, "docker stats --no-stream --format '{{json .}}'", slow)

    def _read_health(self, snap: Snapshot, res: dict[str, Result]) -> None:
        snap.health, cpu = P.parse_health(res["health"].out, self._prev_cpu)
        if res["health"].rc == 0:
            self._prev_cpu = cpu

    def _read_containers(self, snap: Snapshot, res: dict[str, Result]) -> None:
        if res["ps"].rc == 0:
            snap.containers = P.parse_docker_ps(res["ps"].out)
            P.apply_docker_stats(snap.containers, self._stats_out)
        else:
            snap.errors["containers"] = friendly_error("docker", res["ps"])
        snap.containers.sort(key=lambda c: (c.group or "~", c.name))

    def _read_services(self, snap: Snapshot, res: dict[str, Result]) -> None:
        if res["units"].rc == 0:
            paths = {b.get("Id"): b.get("FragmentPath", "") for b in P.parse_show_blocks(res["unit_paths"].out)}
            snap.services = P.parse_list_units(res["units"].out)
            for s in snap.services:
                s.custom = P.is_custom_unit(paths.get(s.unit, ""))
        else:
            snap.errors["services"] = friendly_error("systemd", res["units"])

    def _read_jobs(self, snap: Snapshot, res: dict[str, Result]) -> None:
        jobs: list[Job] = []
        if res["timers"].rc == 0:
            jobs += P.timer_jobs(res["timers"].out, res["timer_meta"].out)
            failed = {s.unit for s in P.parse_list_units(res["units"].out) if s.active == "failed"} \
                if res["units"].rc == 0 else set()
            for j in jobs:
                j.failed = j.command in failed
        elif res["units"].rc == 0:
            snap.errors["jobs"] = friendly_error("systemd", res["timers"])
        jobs += P.parse_cron_bundle(res["cron"].out)
        jobs.sort(key=lambda j: (not j.failed, not j.custom, j.kind, j.name))
        snap.jobs = jobs

    def _read_listeners(self, snap: Snapshot, res: dict[str, Result]) -> None:
        if res["ss"].rc == 0:
            rows = P.parse_ss(res["ss"].out, merge=False)
            if "sockets" in res and res["sockets"].rc == 0:
                P.guess_programs(rows, *P.parse_sockets(res["sockets"].out))
            snap.listeners = P.merge_listeners(rows)
            self._fill_owners(snap.listeners, snap)
        else:
            snap.errors["listeners"] = friendly_error("ss", res["ss"])

    def _keep_last_good(self, snap: Snapshot, res: dict[str, Result]) -> None:
        """A read that timed out keeps the last good data for its tab instead of showing it empty,
        and says how old it is. Good reads are remembered for next time."""
        sections = {   # section: (command key, who answers, get, set)
            "health": ("health", "", lambda: snap.health, lambda v: setattr(snap, "health", v)),
            "containers": ("ps", "Docker", lambda: snap.containers, lambda v: setattr(snap, "containers", v)),
            "services": ("units", "systemd", lambda: snap.services, lambda v: setattr(snap, "services", v)),
            "jobs": ("timers", "systemd", lambda: [j for j in snap.jobs if j.kind == "timer"],
                     lambda v: setattr(snap, "jobs", v + [j for j in snap.jobs if j.kind != "timer"])),
            "listeners": ("ss", "ss", lambda: snap.listeners, lambda v: setattr(snap, "listeners", v)),
        }
        for section, (key, who, get, put) in sections.items():
            r = res[key]
            if r.rc == 0:
                self._good[section] = (get(), snap.taken_at)
            elif r.rc == TIMED_OUT and section in self._good:
                data, at = self._good[section]
                put(data)
                if who:
                    snap.errors[section] = (f"{who} is slow to answer right now; showing what it said at "
                                            f"{time.strftime('%H:%M:%S', time.localtime(at))}.")
        snap.jobs.sort(key=lambda j: (not j.failed, not j.custom, j.kind, j.name))

    # ── actions: only what you confirmed on screen ──

    def perform(self, action: Action) -> Result:
        """Run one confirmed action. Root actions go through `sudo -n` (never prompts here: the
        screen asks for your password itself when sudo needs one)."""
        if action.edit_cron:
            r = self._edit_cron(*action.edit_cron)
            shown = f"{'pause' if action.edit_cron[2] else 'resume'} a line in {action.edit_cron[0]}'s crontab"
        else:
            sudo = "sudo -n " if action.root and not self.is_root else ""
            shown = sudo + action.command
            r = self.runner.run(shown, timeout=max(60.0, self.timeout), input=action.stdin)
        log_action(shown, r)
        if action.root and not self.is_root:
            self._sudo = None          # sudo may work now (password just entered): ask again next read
        return r

    def _edit_cron(self, owner: str, line: str, pause: bool) -> Result:
        sudo = "" if owner == self.me else ("sudo -n " if not self.is_root else "")
        who = "" if owner == self.me else f"-u {shlex.quote(owner)} "
        cur = self.runner.run(f"{sudo}crontab {who}-l", timeout=self.timeout)
        if cur.rc != 0:
            return cur
        try:
            new = P.set_cron_paused(cur.out, line, pause)
        except LookupError as e:
            return Result(1, "", f"{e}: refresh (r) and try again")
        return self.runner.run(f"{sudo}crontab {who}-", timeout=self.timeout, input=new)

    def follow(self, action: Action) -> subprocess.Popen:
        return self.runner.follow(action.command)

    def _fill_owners(self, listeners: list[Listener], snap: Snapshot) -> None:
        published = P.published_ports(snap.containers)
        by_id = {c.id: c.name for c in snap.containers}
        pids = sorted({l.pid for l in listeners if l.pid} | {p for l in listeners for p in l.candidates})
        cgroups: dict[int, str] = {}
        if pids:
            script = ("for p in " + " ".join(str(p) for p in pids) +
                      "; do printf '%s ' $p; tr '\\n' ' ' < /proc/$p/cgroup 2>/dev/null; echo; done")
            for line in self._run(script, 10).out.splitlines():
                pid, _, rest = line.partition(" ")
                if pid.isdigit():
                    cgroups[int(pid)] = rest
        for l in listeners:
            owner = published.get((l.proto, l.port), "")
            if not owner and l.pid in cgroups:
                owner = P.owner_from_cgroup(cgroups[l.pid], by_id)
            if not owner and l.candidates:
                # several processes of one program could own it: name the owner only if they share one
                owners = {P.owner_from_cgroup(cgroups.get(p, ""), by_id) for p in l.candidates}
                owner = owners.pop() if len(owners) == 1 else ""
            l.owner = owner

    # ── details pane: read-only, fetched for the highlighted row only ──

    def details(self, kind: str, obj) -> str:
        q = shlex.quote
        if kind == "container":
            info = self._run(
                "docker inspect -f 'Restart policy: {{.HostConfig.RestartPolicy.Name}}\n"
                "Restarted: {{.RestartCount}} times\nStarted: {{.State.StartedAt}}\n"
                "Exit code: {{.State.ExitCode}}{{if .State.Error}}\nError: {{.State.Error}}{{end}}' "
                + q(obj.name)).out
            logs = self._run(f"docker logs --tail 25 {q(obj.name)} 2>&1", 10).out
            return (f"{obj.name}  ({obj.image})\n{obj.status}\nPorts: {obj.ports or 'none published'}\n"
                    f"{P.local_times(info.strip())}\n\n── last log lines ──\n{logs.rstrip() or '(no logs)'}")
        if kind == "service":
            r = self._run(f"systemctl status --no-pager -l -n 20 {q(obj.unit)} 2>&1")
            return r.out.rstrip() or r.err
        if kind == "job":
            if obj.kind == "timer":
                t = self._run(f"systemctl cat {q(obj.name + '.timer')} 2>&1 | grep -v '^#'").out.strip()
                s = self._run(f"systemctl status --no-pager -l -n 15 {q(obj.command)} 2>&1").out.rstrip()
                return f"{job_summary(obj)}\n\n── timer file ──\n{t}\n\n── last run ──\n{s}"
            return job_summary(obj)
        if kind == "listener":
            return listener_summary(obj)
        return ""


def job_summary(j: Job) -> str:
    lines = [f"{j.name}  ({'systemd timer' if j.kind == 'timer' else 'cron job'})",
             f"When: {j.schedule}"]
    if j.raw:
        lines.append(f"Cron expression: {j.raw}")
    if j.next_run:
        lines.append(f"Next run: {j.next_run}")
    if j.last_run:
        lines.append(f"Last run: {j.last_run}")
    lines += [f"Runs: {j.command}", f"As user: {j.user or '?'}", f"Defined in: {j.source}"]
    if not j.custom:
        lines.append("This is the operating system's own housekeeping job.")
    if j.failed:
        lines.append("⚠ The last run failed. Check the log below.")
    return "\n".join(lines)


def listener_summary(l: Listener) -> str:
    from .model import what_is
    what = what_is(l)
    addrs = [("all addresses (" + a + ")" if a == "0.0.0.0" else a) for a in (l.addresses or [l.address])]
    lines = [f"Port {l.port}/{l.proto}" + (f": {what}" if what != "?" else ""),
             f"Listening on: {', '.join(addrs)}",
             f"Who can reach it: {l.reach}"]
    if l.owner:
        lines.append(f"Belongs to: {l.owner}")
    if l.process:
        lines.append(f"Process: {l.process}" + (f" (pid {l.pid})" if l.pid else ""))
    if l.guessed:
        lines.append("picc worked out the program from the port and what's running: without "
                     "passwordless sudo it can't see other users' sockets directly.")
    if not l.owner and not l.process:
        lines.append("Owner unknown: the process belongs to another user. "
                     "Passwordless sudo for 'ss' would show it.")
    return "\n".join(lines)


LOG_FILE = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state")) / "picc" / "actions.log"


def log_action(command: str, r: Result) -> None:
    """Every action picc runs is written down, so you can see later what was done and when."""
    try:
        # owner-only: commands can carry things other users shouldn't read
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(LOG_FILE.parent, 0o700)
        fd = os.open(LOG_FILE, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        os.fchmod(fd, 0o600)                       # also tighten a log made by an older picc
        with os.fdopen(fd, "a") as f:
            err = (r.err or "").strip().splitlines()
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')}  rc={r.rc}  {command}"
                    + (f"  ({err[0]})" if r.rc and err else "") + "\n")
    except OSError:
        pass


def needs_password(r: Result) -> bool:
    """sudo -n failed only because it wants a password (as opposed to 'not allowed')."""
    e = (r.err or "").lower()
    return r.rc != 0 and ("password is required" in e or "a terminal is required" in e)


def action_error(r: Result) -> str:
    lines = [l for l in (r.err or r.out).strip().splitlines() if l.strip()]
    if r.rc == TIMED_OUT:
        return "It didn't finish in time. It may still be working: check again in a moment."
    if needs_password(r):
        return "This needs your password for sudo."
    if "not in the sudoers" in (r.err or "") or "may not run" in (r.err or ""):
        return "Your user isn't allowed to use sudo for this."
    return lines[-1] if lines else f"failed (exit code {r.rc})"
