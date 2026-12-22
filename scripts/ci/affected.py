#!/usr/bin/env python3
"""Which docker-compose services does this change touch?

    affected.py <base-ref>      -> prints service names, one per line
    affected.py --all           -> every service CI can start

A service counts as touched when its definition in docker-compose.yml changed
(compared with `docker compose config`, so anchors and comments don't count), when
a file it mounts or reads from the repo changed, or when a service it depends on
(network_mode service:X / depends_on) is touched. Run from the repo root, after
the dummy env files exist (smoke.sh creates them).
"""
import json
import os
import subprocess
import sys
import tempfile

COMPOSE = "docker-compose.yml"
CI_FILE = "scripts/ci/compose.ci.yml"
# Can't run on a GitHub runner (needs a real Cloudflare token). Config is still validated.
SKIP = {"cloudflared"}
# Repo files a service reads that aren't visible in its compose definition.
PATHS = {
    "qbittorrent/custom-cont-init.d/": ["qbittorrent"],
    "qbittorrent/vpn.env.example": ["gluetun"],
    "cloudflared/": ["cloudflared"],
    "config/kometa/": ["kometa"],
    "kagentdb/": ["kagent-db"],
    "watchsync/": ["watchsync"],
    CI_FILE: ["*"],
    "scripts/ci/": ["*"],
    ".github/workflows/compose-smoke.yml": ["*"],
}


def config(path: str) -> dict:
    out = subprocess.run(
        ["docker", "compose", "--project-directory", ".", "-f", path,
         "--profile", "*", "config", "--format", "json", "--no-interpolate"],
        check=True, capture_output=True, text=True).stdout
    return json.loads(out)["services"]


def base_config(ref: str) -> dict:
    try:
        old = subprocess.run(["git", "show", f"{ref}:{COMPOSE}"], check=True,
                             capture_output=True, text=True).stdout
    except subprocess.CalledProcessError:
        return {}
    with tempfile.NamedTemporaryFile("w", suffix=".yml", dir=".", delete=False) as f:
        f.write(old)
    try:
        return config(f.name)
    except subprocess.CalledProcessError:
        return {}
    finally:
        os.unlink(f.name)


def links(services: dict) -> dict:
    """service -> services it needs (network namespace or depends_on)."""
    need = {}
    for name, s in services.items():
        deps = set((s.get("depends_on") or {}).keys())
        nm = s.get("network_mode", "")
        if nm.startswith("service:"):
            deps.add(nm.split(":", 1)[1])
        need[name] = deps
    return need


def main() -> None:
    head = config(COMPOSE)
    runnable = sorted(set(head) - SKIP)
    if sys.argv[1:] == ["--all"]:
        print("\n".join(runnable))
        return
    ref = sys.argv[1]
    old = base_config(ref)
    touched = {n for n, s in head.items() if old.get(n) != s}
    files = subprocess.run(["git", "diff", "--name-only", f"{ref}...HEAD"],
                           check=True, capture_output=True, text=True).stdout.split()
    for f in files:
        for prefix, names in PATHS.items():
            if f == prefix or f.startswith(prefix):
                touched |= set(runnable) if "*" in names else set(names)
    # Anything that runs inside or after a touched service is touched too.
    need = links(head)
    grew = True
    while grew:
        grew = False
        for name, deps in need.items():
            if name not in touched and deps & touched:
                touched.add(name)
                grew = True
    print("\n".join(sorted(touched & set(runnable))))


if __name__ == "__main__":
    main()
