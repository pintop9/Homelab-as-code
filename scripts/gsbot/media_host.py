"""
media_host.py: where the media containers and drives live (no Telegram code here)

The bot runs on the Pi. The media apps (Plex, Jellyfin, Kometa, qBittorrent, the *arr apps, Jackett,
FlareSolverr, Gluetun, cloudflared) and the media drives can live on a second machine, the media PC
(README → "Media on a second machine"). Every module asks this one for the docker command of a
container, or wraps a drive/mount shell command, so nothing else needs to know where things are.

  MEDIA_HOST         SSH name of the media PC, as in ~/.ssh/config (media/link-pi.sh writes
                     "Host gsbot-media"). Empty (default) = everything on this machine, as before.
  MEDIA_CONTAINERS   containers that run there (default: every container of the media, downloader,
                     vpn and remote roles)
  MEDIA_REPO         the repo folder on the media PC, for `docker compose` there (default: read
                     from gluetun's compose label)

Docker on the media PC is reached with docker's own `-H ssh://MEDIA_HOST` (it runs
`docker system dial-stdio` over SSH); shell commands with `ssh MEDIA_HOST -- <cmd>`.
"""
from __future__ import annotations

import os
import re
import shlex
import subprocess
import threading

DEFAULT_MEDIA_CONTAINERS = ("plex", "jellyfin", "kometa", "cloudflared", "gluetun", "qbittorrent",
                            "jackett", "flaresolverr", "sonarr", "radarr", "bazarr", "watchsync")


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


# an ssh alias or user@host: never something ssh could read as an option ("-oProxyCommand=…")
# or the shell as more than one word
_HOST_OK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@-]{0,252}$")
HOST = _env("MEDIA_HOST")
if HOST and not _HOST_OK.match(HOST):
    print(f"[media] ignoring MEDIA_HOST={HOST[:40]!r}: expected an ssh alias like gsbot-media")
    HOST = ""
CONTAINERS = {c.strip() for c in _env("MEDIA_CONTAINERS", ",".join(DEFAULT_MEDIA_CONTAINERS)).split(",")
              if c.strip()}
# Held while the stream guard (docker pause/unpause) or the scheduler (docker start/stop) reads a
# container's state and changes it, so the two never act on the same container at once.
CONTAINER_LOCK = threading.Lock()
SSH_OPTS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=6", "-o", "ServerAliveInterval=10"]
_repo_cache: str | None = None


def remote() -> bool:
    """True when the media apps and drives are on another machine."""
    return bool(HOST)


def on_media(container: str) -> bool:
    return remote() and container in CONTAINERS


def where(container: str | None = None) -> str:
    """'media PC' or 'Pi', for messages."""
    return "media PC" if (on_media(container) if container else remote()) else "Pi"


# ---------------------------------------------------------------- docker
def docker_argv(container: str | None = None, *, media: bool | None = None) -> list[str]:
    """argv prefix for docker on the machine that runs `container` (or media=True/False)."""
    use = on_media(container) if media is None and container else bool(media) and remote()
    return ["docker", "-H", f"ssh://{HOST}"] if use else ["docker"]


def docker_sh(container: str | None = None, *, media: bool | None = None) -> str:
    """The same as a shell-command prefix."""
    return " ".join(shlex.quote(a) for a in docker_argv(container, media=media))


def hosts() -> list[tuple[str, list[str]]]:
    """(label, docker argv) for every machine with containers: the Pi, then the media PC."""
    out = [("Pi", ["docker"])]
    if remote():
        out.append(("media PC", ["docker", "-H", f"ssh://{HOST}"]))
    return out


# ---------------------------------------------------------------- shell
def wrap(cmd: str) -> str:
    """A shell command for the machine with the media drives: unchanged when they're local,
    else run there over SSH (its output and exit code come back as if local)."""
    if not remote():
        return cmd
    return " ".join(["ssh", *SSH_OPTS, shlex.quote(HOST), "--", shlex.quote(cmd)])


def run(cmd: str, timeout: int = 60, stdin: str | None = None) -> tuple[int, str]:
    """Run a shell command where the media apps and drives are. (exit code, stdout+stderr)."""
    try:
        p = subprocess.run(wrap(cmd), shell=True, capture_output=True, text=True, timeout=timeout,
                           errors="replace", input=stdin)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except subprocess.TimeoutExpired:
        return 124, "[TIMEOUT]"


def read_file(path: str) -> str | None:
    """A text file on the media PC (or here, when local). None if it doesn't exist."""
    if not remote():
        try:
            return open(path).read()
        except OSError:
            return None
    rc, out = run(f"cat {shlex.quote(path)}", 20)
    return out if rc == 0 else None


def write_file(path: str, text: str) -> bool:
    """Replace a file on the media PC atomically, mode 600 (secrets live in these)."""
    q = shlex.quote(path)
    return run(f"umask 077; cat > {q}.tmp && chmod 600 {q}.tmp && mv -f {q}.tmp {q}", 20, stdin=text)[0] == 0


def isdir(path: str) -> bool:
    """os.path.isdir on the machine with the drives."""
    if not remote():
        return os.path.isdir(path)
    return run(f"test -d {shlex.quote(path)}", 15)[0] == 0


def repo() -> str:
    """The repo folder on the media PC (for docker compose there)."""
    global _repo_cache
    if not remote():
        return ""
    if _repo_cache is None:
        _repo_cache = _env("MEDIA_REPO")
        if not _repo_cache:
            try:
                p = subprocess.run(docker_argv(media=True) + [
                    "inspect", "-f", '{{index .Config.Labels "com.docker.compose.project.working_dir"}}',
                    "gluetun"], capture_output=True, text=True, timeout=20)
                _repo_cache = p.stdout.strip() if p.returncode == 0 else ""
            except (OSError, subprocess.TimeoutExpired):
                _repo_cache = ""
    return _repo_cache
