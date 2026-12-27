#!/usr/bin/env python3
"""
deploy_health.py — did a deploy break what was running? Used by scripts/pi-deploy.sh.

    deploy_health.py snapshot --project-dir DIR [--bot-service gsbot] > before.json
    deploy_health.py check before.json --project-dir DIR [--containers] [--bot] [--wait 180]
    deploy_health.py images before.json     # "<image id> <name>" that ran before, for a rollback

`check` compares the Pi now with the snapshot taken before the deploy:
  --containers  every container of this repo's compose stack that was up before (running or
                paused, not unhealthy) must be up again: not exited, not restarting, not unhealthy,
                and not restarted twice or more by Docker while it is watched. A container whose
                service the deploy took out of docker-compose.yml (--removed) may be gone
  --bot         (the deploy restarted the bot) its systemd service must be active and must not
                crash and restart while watched, nor run only as its rescue mode (scripts/gsbot/rescue.py)
Containers that were stopped or broken before the deploy are left out, so one you stopped on
purpose never counts against a deploy. A health check still "starting" when the wait ends is only
a warning (slow starts aren't failures; Docker marks a real failure "unhealthy").

An overloaded machine (1-minute load average over --busy-load per core) can't answer health checks in
time. A running container whose checks since the last good one were all cut off by Docker's own timeout
then counts as not checked, not as broken: the watch goes on, up to --busy-wait seconds. Once the machine
is calm (and stayed so for 6 samples, so a new check could run) the container counts as usual; if it's
still overloaded at the end, that's a warning and exit code 3.

It samples every --interval seconds. Healthy = --streak clean samples in a row; unhealthy = the same
container or bot problem in --streak samples in a row, or still there when --wait runs out.
Prints one line per finding. Exit: 0 healthy · 1 unhealthy · 2 the check itself couldn't run ·
3 nothing found broken, but some containers couldn't be checked (overloaded machine).
Read-only: it never restarts, edits or deletes anything.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time

WORKDIR_LABEL = "com.docker.compose.project.working_dir"
HEALTH_LOG_KEPT = 5   # Docker keeps only the last 5 health check results
SETTLE_SAMPLES = 6    # a minute at the default interval: longer than one 30 s check plus its 10 s timeout
NOT_CHECKED = "couldn't be checked"


def run(cmd: list[str], timeout: int = 30) -> str:
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    if r.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd[:3])}: {(r.stderr or r.stdout).strip()[:300]}")
    return r.stdout


def timed_out(health: dict) -> bool:
    """True when every health check since the last good one was cut off by Docker's own timeout
    ("Health check exceeded timeout (10s)", exit code -1), so none ran to the end and said "bad"."""
    failed: list[dict] = []
    for entry in reversed(health.get("Log") or []):
        if entry.get("ExitCode") == 0:
            break
        failed.append(entry)
    if not failed or len(failed) < min(int(health.get("FailingStreak") or 0), HEALTH_LOG_KEPT):
        return False
    return all(e.get("ExitCode") == -1 and "health check exceeded timeout" in (e.get("Output") or "").lower()
               for e in failed)


def machine_load() -> list[float] | None:
    """[1-minute load average, cores], or None when it can't be read (then never "overloaded")."""
    try:
        return [os.getloadavg()[0], os.cpu_count() or 1]
    except OSError:
        return None


def containers(project_dir: str) -> dict[str, dict]:
    """{name: {id, status, health, timed_out, restarts}} for this repo's compose containers."""
    ids = run(["docker", "ps", "-aq", "--no-trunc"]).split()
    if not ids:
        return {}
    here = os.path.realpath(project_dir)
    try:
        found = json.loads(run(["docker", "inspect", *ids], timeout=60))
    except RuntimeError:   # one went away between ps and inspect: look at them one by one
        found = []
        for i in ids:
            try:
                found += json.loads(run(["docker", "inspect", i]))
            except (RuntimeError, ValueError):
                continue
    out: dict[str, dict] = {}
    for c in found:
        labels = (c.get("Config") or {}).get("Labels") or {}
        workdir = labels.get(WORKDIR_LABEL)
        if not workdir or os.path.realpath(workdir) != here:
            continue
        name = (c.get("Name") or "").lstrip("/")
        if not name or name.endswith("-old"):   # set aside by pi-deploy.sh on purpose
            continue
        state = c.get("State") or {}
        out[name] = {
            "id": c.get("Id", ""),
            "status": state.get("Status", ""),
            "health": (state.get("Health") or {}).get("Status", ""),
            "timed_out": timed_out(state.get("Health") or {}),
            "exit": state.get("ExitCode", 0),
            "restarts": int(c.get("RestartCount") or 0),
            "image": c.get("Image", ""),                              # the image id it ran
            "ref": (c.get("Config") or {}).get("Image", ""),          # the name it was started by
            "service": labels.get("com.docker.compose.service", ""),
        }
    return out


UNKNOWN_BOT = "bot: couldn't read its state"


def bot(service: str) -> dict | None:
    """{state, restarts, pid} of the bot's systemd service, or None when it isn't installed.
    A `systemctl show` that fails gives {"state": "unknown", "error": ...}: not a healthy bot."""
    if not service:
        return None
    try:
        text = run(["systemctl", "show", service, "-p", "LoadState", "-p", "ActiveState",
                    "-p", "NRestarts", "-p", "MainPID", "-p", "WorkingDirectory"])
    except OSError:   # no systemctl on this machine: no bot service to check
        return None
    except (RuntimeError, subprocess.TimeoutExpired) as e:
        return {"state": "unknown", "error": str(e)[:200] or type(e).__name__, "restarts": 0, "pid": "0"}
    props = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
    if props.get("LoadState") != "loaded":
        return None
    out = {"state": props.get("ActiveState", ""), "restarts": int(props.get("NRestarts") or 0),
           "pid": props.get("MainPID", "0")}
    rescue = in_rescue(props.get("WorkingDirectory", ""), out["pid"])
    if rescue:
        out["rescue"] = rescue
    return out


def in_rescue(workdir: str, pid: str) -> str:
    """What failed, when the bot runs but only as its stand-in (scripts/gsbot/rescue.py: it couldn't
    start, so a small bot answers /fix). That process is active and doesn't restart, so without
    this a deploy that broke the bot's start would look healthy and never be rolled back."""
    if not workdir or not pid or pid == "0":
        return ""
    try:
        with open(os.path.join(workdir, "rescue_state.json"), encoding="utf-8") as fh:
            st = json.load(fh)
    except (OSError, ValueError):
        return ""
    if not isinstance(st, dict) or not st.get("active") or str(st.get("pid")) != str(pid):
        return ""
    return str(st.get("where") or "couldn't start")[:80]


def snapshot(project_dir: str, service: str) -> dict:
    # Docker not answering doesn't stop the bot's check: the bot runs without Docker
    try:
        found, docker_error = containers(project_dir), ""
    except Exception as e:   # noqa: BLE001 - any failure here means "can't see containers"
        found, docker_error = {}, str(e)[:200] or type(e).__name__
    return {"containers": found, "docker_error": docker_error, "bot": bot(service),
            "load": machine_load(), "ts": time.time()}


def was_up(c: dict) -> bool:
    return c.get("status") in ("running", "paused") and c.get("health") != "unhealthy"


def evaluate(before: dict, first: dict, now: dict, *, check_containers: bool, check_bot: bool,
             bot_required: bool = False, ignore: frozenset[str] = frozenset(),
             removed: frozenset[str] = frozenset(), busy: str = "") -> tuple[list[str], list[str]]:
    """(problems, pending) for one sample. Pure, so it is easy to test.

    before: the snapshot taken before the deploy; first: the first sample after it (the baseline
    for restart counts); now: the current sample. pending = not settled yet (health starting,
    bot activating): neither healthy nor a failure. removed: compose services the deploy took out;
    their containers may go (one of another service that took over the name is still checked).
    busy: how loaded the machine is when that's too much ("load 26 on 4 cores"), else "": health checks
    that only timed out are then pending.
    """
    problems: list[str] = []
    pending: list[str] = []
    if check_containers and before.get("docker_error"):
        check_containers = False   # nothing known about the containers before the update
    if check_containers and now.get("docker_error"):
        problems.append(f"docker: not answering ({now['docker_error']})")
        check_containers = False
    if check_containers:
        start = first.get("containers", {})
        for name, b in sorted(before.get("containers", {}).items()):
            if name in ignore or not was_up(b):
                continue
            a = now.get("containers", {}).get(name)
            if b.get("service") in removed and (a is None or a.get("service") in removed):
                continue
            if a is None:
                problems.append(f"{name}: gone (it was running before the update)")
                continue
            base = start.get(name)
            # one restart can be a slow dependency; two or more while watched is a crash loop
            if base and base.get("id") == a.get("id") and a.get("restarts", 0) - base.get("restarts", 0) >= 2:
                problems.append(f"{name}: restarted {a['restarts'] - base['restarts']}× since the update")
            elif a.get("status") == "restarting":
                problems.append(f"{name}: keeps restarting")
            elif a.get("status") not in ("running", "paused"):
                problems.append(f"{name}: {a.get('status') or 'not running'} (exit code {a.get('exit', '?')})")
            elif (busy and a.get("status") == "running" and a.get("timed_out")
                  and a.get("health") in ("unhealthy", "starting")):
                pending.append(f"{name}: {NOT_CHECKED}, its health check timed out while the Pi was too busy ({busy})")
            elif a.get("health") == "unhealthy":
                problems.append(f"{name}: unhealthy")
            elif a.get("health") == "starting":
                pending.append(f"{name}: health check still starting")
    if check_bot:
        b0, b1, bn = before.get("bot"), first.get("bot"), now.get("bot")
        if bn is not None and ((b0 and b0.get("state") == "active") or bot_required):
            if bn.get("error"):   # not known: keep watching; if it stays so, the check can't tell
                pending.append(f"{UNKNOWN_BOT} ({bn['error']})")
            elif bn.get("state") in ("activating", "reloading"):
                pending.append("bot: starting")
            elif bn.get("state") != "active":
                problems.append(f"bot: {bn.get('state') or 'not running'}")
            elif bn.get("rescue"):
                problems.append(f"bot: couldn't start, only its rescue mode runs ({bn['rescue']})")
            elif b1 and bn.get("restarts", 0) > b1.get("restarts", 0):
                problems.append(f"bot: crashed and restarted {bn['restarts'] - b1['restarts']}× since the update")
    return problems, pending


def images_before(before: dict, ignore: frozenset[str] = frozenset()) -> list[str]:
    """'<image id> <name>' for each container that was up before the update, so a rollback can
    point the names back at the images that ran (a mutable tag may point at a new image now)."""
    seen: dict[str, str] = {}
    for name, c in sorted(before.get("containers", {}).items()):
        if name in ignore or not was_up(c) or not c.get("image") or not c.get("ref"):
            continue
        if c["ref"].startswith("sha256:") or " " in c["ref"]:
            continue
        seen.setdefault(c["ref"], c["image"])
    return [f"{iid} {ref}" for ref, iid in seen.items()]


def services_before(before: dict, ignore: frozenset[str] = frozenset()) -> list[str]:
    """The compose services whose containers were up before the update: all a rollback starts
    again, so it never starts a service that wasn't running (e.g. one of an inactive profile)."""
    return sorted({c["service"] for name, c in before.get("containers", {}).items()
                   if name not in ignore and c.get("service") and was_up(c)} - set(ignore))


def watch(before: dict, sample, *, wait: float, interval: float, streak: int,
          busy_wait: float = 0, busy_load: float = 3, sleep=time.sleep, clock=time.monotonic,
          **opts) -> tuple[bool, list[str], list[str]]:
    """Sample until healthy `streak` times in a row, the same problems `streak` times in a row,
    or `wait` runs out. Containers that can't be checked on an overloaded machine get up to
    `busy_wait` in all, plus the time to look again once it's calm.
    Returns (healthy, problems, warnings)."""
    deadline = clock() + wait
    busy_end = clock() + max(wait, busy_wait)
    settle = SETTLE_SAMPLES * interval
    busy, busy_at = "", 0.0
    first = sample()
    now = first
    good = bad = 0
    last: list[str] = []
    while True:
        load, cores = now.get("load") or (0, 1)
        overloaded = load > busy_load * cores
        if overloaded:
            busy, busy_at = f"load {load:.0f} on {cores} cores", clock()
        elif busy and clock() - busy_at >= settle:
            busy = ""
        problems, pending = evaluate(before, first, now, busy=busy, **opts)
        unsure = any(NOT_CHECKED in p for p in pending)
        if unsure:   # not the end yet: leave time to settle and for a full streak after that
            deadline = max(deadline, clock() + settle + streak * interval)
        keys = sorted(p.split(":", 1)[0] for p in problems)   # "plex: ..." → plex
        if problems:
            bad = bad + 1 if keys == last else 1
            good = 0
        elif pending:
            good = bad = 0
        else:
            good, bad = good + 1, 0
        last = keys
        if good >= streak:
            return True, [], []
        if bad >= streak or clock() >= deadline or (unsure and overloaded and clock() >= busy_end):
            if problems:
                return False, problems, pending
            return True, [], [p if NOT_CHECKED in p else f"{p} after {int(wait)}s" for p in pending]
        sleep(interval)
        now = sample()


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, what in (("images", "'<image id> <name>'"), ("services", "the compose services")):
        p = sub.add_parser(name, help=f"{what} of the containers that were up before")
        p.add_argument("before")
        p.add_argument("--ignore", default="")
    for name in ("snapshot", "check"):
        p = sub.add_parser(name)
        p.add_argument("--project-dir", required=True)
        p.add_argument("--bot-service", default="gsbot")
        if name == "check":
            p.add_argument("before")
            p.add_argument("--containers", action="store_true")
            p.add_argument("--bot", action="store_true", help="the deploy restarted the bot")
            p.add_argument("--ignore", default="", help="comma-separated container names to skip")
            p.add_argument("--removed", default="", help="comma-separated compose services the deploy took out")
            p.add_argument("--wait", type=float, default=180)
            p.add_argument("--busy-wait", type=float, default=600,
                           help="seconds in all for an overloaded machine to calm down")
            # 3 per core: the Pi's own history (14 days, 4 cores) has no two containers unhealthy at once
            # from load between 4 and 12, and more and more of them above 12
            p.add_argument("--busy-load", type=float, default=3, help="load average per core that is too much")
            p.add_argument("--interval", type=float, default=10)
            p.add_argument("--streak", type=int, default=4)
    a = ap.parse_args(argv)
    if a.cmd in ("images", "services"):
        with open(a.before, encoding="utf-8") as fh:
            before = json.load(fh)
        if a.cmd == "services" and before.get("docker_error"):
            return 2   # not known which ran before
        lister = images_before if a.cmd == "images" else services_before
        for line in lister(before, frozenset(n for n in a.ignore.split(",") if n)):
            print(line)
        return 0
    try:
        if a.cmd == "snapshot":
            json.dump(snapshot(a.project_dir, a.bot_service), sys.stdout)
            print()
            return 0
        with open(a.before, encoding="utf-8") as fh:
            before = json.load(fh)
        healthy, problems, warnings = watch(
            before, lambda: snapshot(a.project_dir, a.bot_service),
            wait=a.wait, interval=a.interval, streak=max(1, a.streak),
            busy_wait=a.busy_wait, busy_load=a.busy_load,
            check_containers=a.containers, check_bot=a.bot, bot_required=a.bot,
            ignore=frozenset(n for n in a.ignore.split(",") if n),
            removed=frozenset(n for n in a.removed.split(",") if n))
    except Exception as e:   # a broken check must never look like a broken deploy
        print(f"health check couldn't run: {e}", file=sys.stderr)
        return 2
    for w in warnings:
        print(f"WARNING: {w}")
    for p in problems:
        print(f"PROBLEM: {p}")
    if healthy and any(w.startswith(UNKNOWN_BOT) for w in warnings):
        print("health check couldn't run: the bot's state couldn't be read", flush=True)
        return 2
    if healthy and any(NOT_CHECKED in w for w in warnings):
        return 3
    if healthy:
        print("healthy")
    return 0 if healthy else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
