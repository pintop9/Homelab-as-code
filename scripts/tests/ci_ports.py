"""A local test server's port. On the Pi's CI runner (scripts/ci/install-pi-runner.sh) the firewall
lets jobs reach 127.0.0.1 only on TCP ports 47800-47899, so the workflow sets CI_LOOPBACK_PORTS and
servers bind there. Anywhere else it's any free port."""
from __future__ import annotations

import os
import random


def local_server(server_cls, handler):
    """server_cls(("127.0.0.1", port), handler) on a port the runner may reach."""
    rng = os.environ.get("CI_LOOPBACK_PORTS", "").strip()
    if not rng:
        return server_cls(("127.0.0.1", 0), handler)
    lo, hi = (int(x) for x in rng.split("-", 1))
    ports = list(range(lo, hi + 1))
    random.shuffle(ports)   # jobs on other runners may hold some of them
    for port in ports:
        try:
            return server_cls(("127.0.0.1", port), handler)
        except OSError:
            continue
    raise OSError(f"no free port in CI_LOOPBACK_PORTS={rng}")
