"""Read containers on this machine straight from the Docker socket.

Each `docker ps` / `docker inspect` the bot runs starts a new process, and on a Pi 4 the docker
CLI costs about 50-150 ms of CPU every time. Several bot jobs ask about containers every 30-60
seconds, so this module asks the Docker Engine over its unix socket instead (no new process), and
the callers fall back to the CLI when the socket can't be used.

Only reads. Anything that changes a container (restart, logs, exec) still goes through the CLI.
"""
from __future__ import annotations

import http.client
import json
import os
import socket
import urllib.parse

DEFAULT_SOCKET = "/var/run/docker.sock"


class Unavailable(Exception):
    """The socket can't be used here (missing, no permission, remote DOCKER_HOST, bad reply)."""


def socket_path() -> str | None:
    """The local Docker socket, or None when DOCKER_HOST points somewhere that isn't a unix socket."""
    host = os.environ.get("DOCKER_HOST", "").strip()
    if not host:
        return DEFAULT_SOCKET
    if host.startswith("unix://"):
        return host[len("unix://"):] or DEFAULT_SOCKET
    return None


class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float):
        super().__init__("localhost", timeout=timeout)
        self._path = path

    def connect(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            s.settimeout(self.timeout)
            s.connect(self._path)
        except OSError:
            s.close()
            raise
        self.sock = s


def _get(path: str, timeout: float = 10, missing_ok: bool = False):
    sock = socket_path()
    if not sock:
        raise Unavailable("DOCKER_HOST is not a local unix socket")
    conn = _UnixConnection(sock, timeout)
    try:
        conn.request("GET", path, headers={"Host": "docker"})
        resp = conn.getresponse()
        body = resp.read()
    except (OSError, http.client.HTTPException) as e:
        raise Unavailable(f"docker socket {sock}: {e}") from e
    finally:
        conn.close()
    if resp.status == 404 and missing_ok:
        return None
    if resp.status != 200:
        raise Unavailable(f"docker socket {path}: HTTP {resp.status}")
    try:
        return json.loads(body)
    except ValueError as e:
        raise Unavailable(f"docker socket {path}: bad JSON ({e})") from e


def inspect(name_or_id: str, timeout: float = 10) -> dict | None:
    """Same data as `docker inspect NAME` (one container), or None when it doesn't exist."""
    return _get(f"/containers/{urllib.parse.quote(name_or_id, safe='')}/json", timeout, missing_ok=True)


def inspect_all(timeout: float = 10) -> list[dict]:
    """Same data as `docker inspect $(docker ps -aq)`: every container, running or not."""
    out = []
    for c in _get("/containers/json?all=1", timeout) or []:
        full = inspect(c.get("Id", ""), timeout)
        if full is not None:  # removed between the list and the inspect
            out.append(full)
    return out
