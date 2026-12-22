"""PC backup mode: run picc on the PC (WSL) and drive the Pi over SSH, and say clearly what's wrong
when the Pi doesn't answer.

Every read and action in picc is already one shell string, so SSHRunner only has to carry that
string to the Pi. One SSH connection is kept open in the background (ControlMaster), so the many
small reads don't each pay for a new login.
"""
from __future__ import annotations

import base64
import os
import re
import shlex
import socket
import struct
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from .source import TIMED_OUT, Result, _env

REMOTE_ENV = "LC_ALL=C.UTF-8 SYSTEMD_PAGER= SYSTEMD_COLORS=0 PAGER=cat"
WSL_DEFAULT = "*"                       # SSHRunner.wsl: WSL's default distro
_DISTRO_OK = re.compile(r"^[A-Za-z0-9][\w.-]*$")


def _config_remote_command(host: str, port: int | None) -> str:
    """The RemoteCommand ~/.ssh/config gives this host ('' if none)."""
    try:
        out = subprocess.run(["ssh", "-G"] + (["-p", str(port)] if port else []) + ["--", host],
                             capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""
    for line in out.splitlines():
        k, _, v = line.partition(" ")
        if k == "remotecommand" and v.strip().lower() != "none":
            return v.strip()
    return ""


class SSHRunner:
    """Runs each command on the target: ssh <host> sh -c '<command>'.

    A Windows target (OpenSSH lands in cmd.exe) is read through WSL: picc notices cmd, or a
    `RemoteCommand wsl ...` in ~/.ssh/config, and sends each command as a script on stdin to
    `wsl [-d <distro>] --exec sh -s`, so cmd never parses it. PICC_WSL=<distro> (or wsl=) forces it."""

    def __init__(self, host: str, port: int | None = None, connect_timeout: int = 6,
                 wsl: str | None = None):
        self.host = host
        self.port = port
        self.connect_timeout = connect_timeout
        self.label = f"over SSH: {host}"
        ctl = Path.home() / ".ssh"
        self.control = str(ctl / "picc-%C")
        # None: not known yet; "": a POSIX shell; WSL_DEFAULT or a distro name: Windows, through WSL
        self.wsl = wsl if wsl is not None else (os.environ.get("PICC_WSL") or None)
        if self.wsl:
            self._set_wsl(self.wsl)

    def base(self) -> list[str]:
        # RemoteCommand / RequestTTY in ~/.ssh/config are for logging in by hand (e.g. straight into
        # WSL); with them ssh refuses picc's command ("Cannot execute command-line and remote command")
        args = ["ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={self.connect_timeout}",
                "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=2",
                "-o", "RemoteCommand=none", "-o", "RequestTTY=no",
                "-o", "ControlMaster=auto", "-o", f"ControlPath={self.control}", "-o", "ControlPersist=120"]
        if self.port:
            args += ["-p", str(self.port)]
        # "--" ends ssh's own options; after the destination it would become part of the command
        return args + ["--", self.host]

    def argv(self, cmd: str) -> list[str]:
        # ssh joins its arguments into one string for the Pi's login shell, so quote the command once
        return self.base() + [f"{REMOTE_ENV} sh -c {shlex.quote(cmd)}"]

    # ── Windows targets: through WSL ────────────────────────────────────────

    def _set_wsl(self, distro: str) -> None:
        if distro != WSL_DEFAULT and not _DISTRO_OK.match(distro):
            raise ValueError(f"not a WSL distro name: {distro!r}")
        self.wsl = distro
        self.label = f"over SSH: {self.host}, WSL" + ("" if distro == WSL_DEFAULT else f" {distro}")

    def wsl_argv(self) -> list[str]:
        d = "" if self.wsl == WSL_DEFAULT else f" -d {self.wsl}"
        return self.base() + [f"wsl{d} --cd ~ --exec sh -s"]

    @staticmethod
    def wsl_script(cmd: str, input: str | None = None) -> str:
        """The script `sh -s` reads. The command runs in a { } group, which sh reads whole before it
        runs it, with its own stdin (the input, or nothing) so it can't eat the rest of the script."""
        if input is None:
            head, feed = "", " </dev/null"
        else:   # base64: any bytes, no quoting; the pipe makes the group a subshell, hence `exit $?`
            head, feed = f"printf %s '{base64.b64encode(input.encode()).decode()}' | base64 -d | ", ""
        return f"export {REMOTE_ENV}\n{head}{{ {cmd}\n}}{feed}\nexit $?\n"

    def _detect(self) -> None:
        """Decide once whether the target is a POSIX shell or Windows (then WSL)."""
        if self.wsl is not None:
            return
        rc = _config_remote_command(self.host, self.port)
        m = re.match(r"\s*wsl(?:\.exe)?\b(.*)", rc, re.I)
        if m:
            d = re.search(r"(?:-d|--distribution)\s+(\S+)", m.group(1))
            self._set_wsl(d.group(1) if d and _DISTRO_OK.match(d.group(1)) else WSL_DEFAULT)
            return
        # bare, with no env prefix: cmd.exe would choke on "LC_ALL=..." before echoing anything
        r = self._exec(self.base() + ["echo picc-$((1+1))"], self.connect_timeout + 4, None)
        if "picc-2" in r.out:
            self.wsl = ""
        elif r.rc == 0 and "picc-" in r.out:      # cmd.exe / PowerShell left $((1+1)) alone
            self._set_wsl(WSL_DEFAULT)
        # SSH failed: stay undecided and ask again next time

    # ── running ─────────────────────────────────────────────────────────────

    def _plain(self, cmd: str, timeout: float, input: str | None = None) -> Result:
        return self._exec(self.argv(cmd), timeout, input)

    def _exec(self, argv: list[str], timeout: float, input: str | None) -> Result:
        try:
            Path.home().joinpath(".ssh").mkdir(mode=0o700, exist_ok=True)
            p = subprocess.run(argv, capture_output=True, text=True, input=input,
                               stdin=None if input is not None else subprocess.DEVNULL,
                               timeout=timeout, env=_env(), errors="replace")
            return Result(p.returncode, p.stdout, p.stderr)
        except subprocess.TimeoutExpired:
            return Result(TIMED_OUT, "", f"timed out after {timeout:.0f}s")
        except OSError as e:
            return Result(127, "", str(e))

    def run(self, cmd: str, timeout: float = 15, input: str | None = None) -> Result:
        self._detect()
        if self.wsl:
            return self._exec(self.wsl_argv(), timeout, self.wsl_script(cmd, input))
        return self._plain(cmd, timeout, input)

    def follow(self, cmd: str) -> subprocess.Popen:
        self._detect()
        wsl = bool(self.wsl)
        p = subprocess.Popen(self.wsl_argv() if wsl else self.argv(cmd), stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT,
                             stdin=subprocess.PIPE if wsl else subprocess.DEVNULL,
                             text=True, errors="replace", bufsize=1, env=_env(), start_new_session=True)
        if wsl:
            try:
                p.stdin.write(self.wsl_script(cmd))
                p.stdin.close()
            except OSError:
                pass
        return p

    def resolve(self) -> tuple[str, int]:
        """The real address and SSH port, as ssh itself would use them (honours ~/.ssh/config)."""
        host, port = self.host.rsplit("@", 1)[-1], self.port or 22
        try:
            out = subprocess.run(["ssh", "-G"] + (["-p", str(self.port)] if self.port else []) + [self.host],
                                 capture_output=True, text=True, timeout=5).stdout
            for line in out.splitlines():
                k, _, v = line.partition(" ")
                if k == "hostname" and v:
                    host = v.strip()
                elif k == "port" and v.strip().isdigit():
                    port = int(v)
        except (OSError, subprocess.TimeoutExpired):
            pass
        return host, port


def ssh_problem(r: Result) -> str:
    """'' if SSH itself worked (the command may still have failed), else why it didn't."""
    if r.rc != 255 and r.rc != TIMED_OUT:
        return ""
    e = (r.err or "").lower()
    if r.rc == TIMED_OUT or "timed out" in e:
        return "timed out"
    if "permission denied" in e:
        return "key refused"
    if "host key verification failed" in e or "remote host identification has changed" in e:
        return "host key changed"
    if "could not resolve" in e or "name or service not known" in e:
        return "name not found"
    if "connection refused" in e:
        return "refused"
    if "no route to host" in e or "network is unreachable" in e:
        return "unreachable"
    return (r.err or "ssh failed").strip().splitlines()[-1][:120] if r.err else "ssh failed"


# ── "Is the Pi down?" checks, run from the PC ───────────────────────────────

@dataclass
class Check:
    name: str
    ok: bool
    detail: str = ""


@dataclass
class Diagnosis:
    host: str
    checks: list[Check] = field(default_factory=list)
    verdict: str = ""
    steps: list[str] = field(default_factory=list)

    @property
    def ssh_ok(self) -> bool:
        return any(c.name.startswith("SSH") and c.ok for c in self.checks)


def tcp_open(host: str, port: int, timeout: float = 2.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def dns_answers(host: str, name: str = "example.com", timeout: float = 2.0) -> bool:
    """Send one DNS question to the Pi (Pi-hole) on UDP 53 and see if it answers."""
    q = struct.pack(">HHHHHH", 0x5049, 0x0100, 1, 0, 0, 0)
    q += b"".join(bytes([len(p)]) + p.encode() for p in name.split(".")) + b"\0" + struct.pack(">HH", 1, 1)
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(timeout)
            s.sendto(q, (host, 53))
            data, _ = s.recvfrom(512)
            return len(data) >= 12 and data[:2] == q[:2] and (data[3] & 0x0F) in (0, 3)
    except OSError:
        return False


def pings(host: str) -> bool:
    try:
        return subprocess.run(["ping", "-c", "1", "-W", "2", host], capture_output=True, timeout=5).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


WEB = [(8053, "Pi-hole admin page"), (8096, "Jellyfin"), (32400, "Plex")]


def diagnose(runner: SSHRunner, probe=None) -> Diagnosis:
    """probe: for tests, a dict of answers instead of touching the network."""
    host, port = runner.resolve() if probe is None else (runner.host, 22)
    p = probe or {}
    ping_ok = p["ping"] if "ping" in p else pings(host)
    port_ok = p["port22"] if "port22" in p else tcp_open(host, port)
    ssh_r = p["ssh"] if "ssh" in p else runner.run("true", timeout=runner.connect_timeout + 4)
    why = ssh_problem(ssh_r) if ssh_r.rc else ""
    dns_ok = p["dns"] if "dns" in p else dns_answers(host)
    web = [(name, p[name] if name in p else tcp_open(host, wport)) for wport, name in WEB]

    d = Diagnosis(host=runner.host)
    d.checks = [Check("Ping (is it on the network?)", ping_ok, "answers" if ping_ok else "no answer"),
                Check(f"SSH port {port} open", port_ok, "open" if port_ok else "closed or no answer"),
                Check("SSH login with your key", not why, "works" if not why else why),
                Check("DNS (Pi-hole) on port 53", dns_ok, "answers" if dns_ok else "no answer")]
    d.checks += [Check(name, ok, "answers" if ok else "no answer") for name, ok in web]

    if not why:
        d.verdict = "The Pi is up. picc can connect."
    elif why == "key refused":
        d.verdict = "The Pi is up, but it refuses picc's SSH key."
        d.steps = [f"Copy your key to the Pi once: ssh-copy-id {runner.host}",
                   "No key yet? Make one first: ssh-keygen -t ed25519   (Enter for every question)"]
    elif why == "host key changed":
        d.verdict = "The Pi's SSH identity changed (new SD card or reinstall?)."
        d.steps = [f"If you reinstalled the Pi, forget the old identity: ssh-keygen -R {host}",
                   "If you didn't, stop here: something else may be answering on the Pi's address."]
    elif why == "name not found":
        d.verdict = f"Your PC can't find '{host}' on the network."
        d.steps = ["Use the Pi's IP address instead: picc --pi pi@192.168.1.x (your router's app lists it).",
                   "Or the .local name, e.g. picc --pi pi@raspberrypi.local"]
    elif not ping_ok and not port_ok:
        d.verdict = "The Pi doesn't answer at all: it's off, frozen, or off the network."
        d.steps = ["Look at the Pi: the red light means power; a blinking green one means it's working.",
                   "Check its network cable (or Wi-Fi) and that the router is on.",
                   "Still nothing after 2 minutes? Unplug its power for 10 seconds and plug it back in.",
                   "It takes about 2 minutes to boot. picc keeps checking and opens by itself when it's back."]
        if not dns_ok:
            d.steps.append("Meanwhile devices may lose internet (Pi-hole is their DNS). On the router, set DNS "
                           "to 1.1.1.1 for now, and back to the Pi when it's up.")
    elif ping_ok and not port_ok:
        d.verdict = "The Pi is on the network, but SSH doesn't answer."
        d.steps = ["It may be busy (a big download or update): wait 2 minutes, picc keeps checking.",
                   "If DNS and the web pages still answer, the Pi is alive: only SSH is stuck.",
                   "Nothing answers for 5 minutes? Unplug its power for 10 seconds."]
    else:
        d.verdict = f"SSH answers but the login failed ({why})."
        d.steps = [f"Try it by hand to see the full message: ssh {runner.host}"]
    if not why and not dns_ok:
        d.verdict = "The Pi is up, but Pi-hole (DNS) doesn't answer: devices may lose internet."
        d.steps = ["Open the Containers tab and restart pihole."]
    return d


# ── settings ────────────────────────────────────────────────────────────────

def configured_host() -> str:
    """PICC_PI from the environment or $XDG_CONFIG_HOME/picc/picc.env (default ~/.config), the file
    install.sh --pi writes (e.g. PICC_PI=pi@192.168.1.20)."""
    if os.environ.get("PICC_PI"):
        return os.environ["PICC_PI"]
    f = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "picc" / "picc.env"
    if f.is_file():
        for line in f.read_text().splitlines():
            k, _, v = line.partition("=")
            if k.strip() == "PICC_PI" and v.strip():
                return v.strip().strip('"').strip("'")
    return ""
