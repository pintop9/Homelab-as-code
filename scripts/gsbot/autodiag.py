"""
🩺 autodiag.py — auto-diagnose missing drives and stopped containers  (/diag)
=================================================================
Every AUTODIAG_INTERVAL seconds it checks:

  Drives      every mount in /etc/fstab (plus AUTODIAG_MOUNTS) is mounted and
              answers (a crashed mergerfs pool says "Transport endpoint is not
              connected" even though it still looks mounted)
  Containers  every container with a restart policy (unless-stopped / always /
              on-failure) is running and not crash-looping (2+ restarts since the
              last check, or LOOP_RESTARTS within the last LOOP_WINDOW checks)

A machine that can't be read (the media PC's SSH or Docker) is one "diagnostics
unavailable" problem; the other machine is still checked, and that machine's open
problems stay open (no "✅ fixed") until it answers again.

When something is wrong it works out WHY from what the Pi shows, then sends
one message per problem with the likely cause, the evidence, and buttons:

  drive gone from USB         → is the disk detected at all? under-voltage? USB
                                disconnects in the kernel log?
  disk there, not mounted     → filesystem errors (needs fsck), wrong type, the
                                systemd mount unit's error
  mergerfs pool down          → which branch drive is missing, or crashed pool
  container stopped           → out of memory (its mem_limit), killed, crashed
                                (exit code + matching log lines), Docker error
                                (port in use, missing folder), or its folder is
                                on a missing drive (reported under that drive)

Buttons: 🔌 Mount / 🔄 Restart, 📜 Logs (+ 🔵 Summarize), 🔵 Explain (local AI,
free), 🟠 Ask Claude (hands the diagnosis to /claude), 🔁 Check again, 🔕 Mute 24h. A problem must show up twice in a row
before it's reported, so an update's recreate doesn't alert. You get a
"✅ fixed" message when it recovers and a reminder every AUTODIAG_REMIND_HOURS. An
alert Telegram didn't take is tried again at the next check.

Env
  AUTODIAG_INTERVAL      seconds between checks (default 60, 0 = off; /diag still works)
  AUTODIAG_IGNORE        containers to skip (default "jellyfin")
  AUTODIAG_MOUNTS        extra mount paths to watch, comma-separated
  AUTODIAG_REMIND_HOURS  re-send an unresolved problem after this long (default 6)

Callback prefix "ad:"
"""
from __future__ import annotations

import asyncio
import calendar
import hashlib
import html
import json
import os
import re
import shlex
import subprocess
import threading
import time

import statefile
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes

try:
    import alert_log as _alert_log
except Exception:  # noqa: BLE001 — the history is optional, alerts are not
    _alert_log = None


try:
    import hermes as _hermes      # lets Hermes jump in on this module's alerts (/alerts → 🤖 Hermes …)
except Exception:  # noqa: BLE001
    _hermes = None

try:
    from fixer import redact
except Exception:  # noqa: BLE001
    def redact(text: str) -> str:
        return text


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name, default) or "").strip()


BOT_DIR = os.path.dirname(os.path.abspath(__file__))
OWNER_ID = int(_env("TELEGRAM_ALLOWED_USER_ID", "0") or "0")
INTERVAL = int(_env("AUTODIAG_INTERVAL", "60") or "0")
IGNORE = {c.strip() for c in _env("AUTODIAG_IGNORE", "jellyfin").split(",") if c.strip()}
EXTRA_MOUNTS = [p.strip().rstrip("/") for p in _env("AUTODIAG_MOUNTS", "").split(",") if p.strip()]
REMIND = float(_env("AUTODIAG_REMIND_HOURS", "6") or "6") * 3600
STATE_FILE = os.path.join(BOT_DIR, "autodiag_state.json")
DOCKER = _env("DOCKER_BIN", "docker")
SUDO = [] if os.geteuid() == 0 else ["sudo", "-n"]

SKIP_FS = {"swap", "proc", "sysfs", "tmpfs", "devpts", "devtmpfs", "none"}
SKIP_TARGETS = {"/", "/boot", "/boot/firmware", "none", "swap"}

# log line → plain-language cause
LOG_PATTERNS = [
    (r"no space left on device", "the disk it writes to is full"),
    (r"read-only file system", "its disk went read-only (usually filesystem errors)"),
    (r"permission denied", "permission problem on its config or media folder (PUID/PGID or folder owner)"),
    (r"address already in use|port is already allocated", "its port is already used by another program"),
    (r"database disk image is malformed|database is locked|sqlite.*corrupt", "its database is corrupted or locked"),
    (r"out of memory|cannot allocate memory|oom", "it ran out of memory"),
    (r"transport endpoint is not connected", "a mergerfs pool it uses crashed"),
    (r"no such file or directory", "a file or folder it needs is missing"),
    (r"connection refused|could not resolve|name or service not known", "it can't reach a service it depends on"),
]


# =============================================================
# 🧰 helpers
# =============================================================
def _drv(args: list[str], timeout: int = 20) -> tuple[int, str]:
    """A drive/kernel command, run where the drives are (the media PC when MEDIA_HOST is set)."""
    import media_host
    if not media_host.remote():
        return _run(args, timeout)
    rc, out = media_host.run(shlex.join(args), timeout)
    return rc, out.strip()


def _dk(name: str | None = None, media: bool | None = None) -> list[str]:
    import media_host
    return media_host.docker_argv(name, media=media) if DOCKER == "docker" else [DOCKER]


def _run(args: list[str], timeout: int = 20) -> tuple[int, str]:
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout + p.stderr).strip()
    except FileNotFoundError:
        return 127, f"{args[0]}: not installed"
    except subprocess.TimeoutExpired:
        return 124, f"{' '.join(args)}: timed out after {timeout}s"


def _load() -> dict:
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save(state: dict) -> None:
    try:
        statefile.write_json(STATE_FILE, state)   # only when it changed
    except OSError:
        pass


def _kid(key: str) -> str:
    """Short id for callback data (Telegram allows 64 bytes)."""
    return hashlib.md5(key.encode()).hexdigest()[:10]


def _esc(s: str) -> str:
    return html.escape(s or "")


def _ago(t: float) -> str:
    s = int(time.time() - t)
    if s < 120:
        return f"{s}s"
    if s < 7200:
        return f"{s // 60} min"
    return f"{s // 3600} h {s % 3600 // 60} min"


# =============================================================
# 💽 drives
# =============================================================
def fstab_entries() -> list[dict]:
    out = []
    import media_host
    raw = media_host.read_file("/etc/fstab")
    if raw is None and media_host.remote():
        raise RuntimeError("SSH could not read /etc/fstab on the media PC.")
    lines = (raw or "").splitlines()
    for ln in lines:
        ln = ln.split("#", 1)[0].strip()
        parts = ln.split()
        if len(parts) < 3:
            continue
        spec, target, fstype = parts[0], parts[1].rstrip("/") or "/", parts[2]
        opts = parts[3] if len(parts) > 3 else ""
        if fstype in SKIP_FS or target in SKIP_TARGETS or "noauto" in opts.split(","):
            continue
        out.append({"spec": spec, "target": target, "fstype": fstype, "opts": opts})
    known = {e["target"] for e in out}
    for p in EXTRA_MOUNTS:
        if p not in known:
            out.append({"spec": "", "target": p, "fstype": "", "opts": ""})
    return out


_PROBE = ("out=$(stat {t} 2>&1) || {{ echo \"$out\" | grep -qiE 'transport endpoint|input/output|stale' "
          "&& echo dead || echo missing; exit 0; }}; mountpoint -q {t} || {{ echo missing; exit 0; }}; "
          "ls {t} >/dev/null 2>&1 && echo ok || echo dead")


def _mount_state(target: str) -> str:
    """'ok' | 'missing' | 'dead' (mounted but not answering)."""
    import media_host
    if media_host.remote():
        rc, out = media_host.run("timeout 15 sh -c " + shlex.quote(_PROBE.format(t=shlex.quote(target))), 25)
        out = out.strip().splitlines()[-1:] or [""]
        return out[0] if out[0] in ("ok", "missing", "dead") else ("dead" if rc == 124 else "missing")
    try:
        os.stat(target)
        mounted = os.path.ismount(target)
    except OSError as e:
        return "dead" if e.errno in (107, 5, 116) else "missing"  # ENOTCONN, EIO, ESTALE
    if not mounted:
        return "missing"
    try:
        os.listdir(target)
    except OSError as e:
        return "dead" if e.errno in (107, 5, 116) else "ok"
    return "ok"


def _exists(path: str) -> bool:
    import media_host
    if not media_host.remote():
        return os.path.exists(path)
    return media_host.run(f"test -e {shlex.quote(path)}", 15)[0] == 0


def _realpath(path: str) -> str:
    import media_host
    if not media_host.remote():
        return os.path.realpath(path)
    rc, out = media_host.run(f"readlink -f {shlex.quote(path)}", 15)
    return out.strip() if rc == 0 and out.strip() else path


def _device_for(spec: str) -> str | None:
    for prefix, d in (("UUID=", "by-uuid"), ("LABEL=", "by-label"),
                      ("PARTUUID=", "by-partuuid"), ("PARTLABEL=", "by-partlabel")):
        if spec.startswith(prefix):
            return f"/dev/disk/{d}/{spec[len(prefix):].strip(chr(34))}"
    return spec if spec.startswith("/dev/") else None


def _throttled() -> str:
    rc, out = _drv(["vcgencmd", "get_throttled"], 5)
    m = re.search(r"0x([0-9a-fA-F]+)", out)
    if rc != 0 or not m:
        return ""
    v = int(m.group(1), 16)
    if v & 0x1:
        return "⚡ Under-voltage RIGHT NOW: the power supply can't keep up."
    if v & 0x10000:
        return "⚡ Under-voltage happened since the last boot."
    return ""


def _kernel_lines(words: list[str], n: int = 6) -> list[str]:
    rc, out = _drv(SUDO + ["dmesg", "-T", "--level=err,warn,info"], 10)
    if rc != 0:
        rc, out = _drv(["journalctl", "-k", "-n", "400", "--no-pager", "-o", "short"], 15)
    if rc != 0:
        return []
    pat = re.compile("|".join(re.escape(w) for w in words), re.I)
    hits = [ln.strip() for ln in out.splitlines() if pat.search(ln)]
    return [_short_line(h) for h in hits[-n:]]


def _short_line(s: str, n: int = 160) -> str:
    return s if len(s) <= n else s[:n] + "…"


def _unit_error(target: str) -> list[str]:
    rc, unit = _drv(["systemd-escape", "--path", "--suffix=mount", target], 5)
    if rc != 0:
        return []
    rc, out = _drv(["systemctl", "status", unit.strip(), "--no-pager", "-n", "6"], 10)
    return [_short_line(ln.strip()) for ln in out.splitlines()
            if re.search(r"fail|error|wrong|dirty|fsck|timeout|not found", ln, re.I)][-4:]


def _usb_disks() -> list[str]:
    rc, out = _drv(["lsblk", "-J", "-o", "NAME,SIZE,LABEL,TRAN,MOUNTPOINT"], 10)
    try:
        devs = json.loads(out).get("blockdevices", [])
    except ValueError:
        return []
    return [f"{d['name']} {d.get('size', '')} {d.get('label') or ''}".strip()
            for d in devs if d.get("tran") in ("usb", "sata", "nvme")]


def diagnose_mount(e: dict, state: str, all_entries: list[dict]) -> dict:
    t, spec, fstype = e["target"], e["spec"], e["fstype"]
    d = {"key": f"mnt:{t}", "kind": "mount", "name": t, "title": f"Drive missing: {t}",
         "cause": "", "evidence": [], "fix": None}
    import media_host
    power = "" if media_host.remote() else _throttled()   # Pi under-voltage; the media PC has a real PSU

    if fstype.startswith("fuse.mergerfs") or fstype == "mergerfs":
        d["title"] = f"Pool down: {t}"
        branches = [b for b in re.split(r"[:]", spec) if b and "=" not in b]
        bad = []
        for b in branches:
            base = b.split("*")[0].rstrip("/") or "/"
            parent = next((x["target"] for x in all_entries
                           if x["target"] != t and (base + "/").startswith(x["target"] + "/")), None)
            if parent and _mount_state(parent) != "ok":
                bad.append(parent)
        if state == "dead":
            d["cause"] = ("The mergerfs pool crashed: it's still listed as mounted but doesn't answer "
                          "(\"Transport endpoint is not connected\"). Remounting it fixes this.")
            d["fix"] = "remount"
        elif bad:
            d["cause"] = (f"It can't come up because the drive it's built from is missing: "
                          f"{', '.join(sorted(set(bad)))}. Fix that drive first, then mount the pool.")
            d["fix"] = "mount"
        else:
            d["cause"] = "The pool isn't mounted, though all its drives are. Mounting it should fix it."
            d["fix"] = "mount"
        d["evidence"] += [f"branches: {', '.join(branches) or spec}"] + _unit_error(t)
        if power:
            d["evidence"].append(power)
        return d

    if state == "dead":
        d["cause"] = "It's mounted but every read fails (I/O error). The disk or its USB link is failing."
        d["evidence"] += _kernel_lines(["I/O error", "usb", "reset", "EXT4-fs error"])
        d["fix"] = "remount"
        return d

    dev = _device_for(spec)
    if dev and not _exists(dev):
        import media_host
        box = "The media PC" if media_host.remote() else "The Pi"
        d["cause"] = (f"{box} doesn't see this disk at all: it's unplugged, has no power, or the "
                      "USB cable/hub dropped it.")
        if power:
            d["cause"] += (" Most likely power: USB drives on a Pi 4 need a powered hub or the "
                           "official 5.1V 3A supply.")
            d["evidence"].append(power)
        d["evidence"] += [f"expected {spec} → {dev} (not present)"]
        disks = _usb_disks()
        d["evidence"].append(f"disks {box[4:]} sees: " + (", ".join(disks) or "none"))
        d["evidence"] += _kernel_lines(["USB disconnect", "usb", "under-voltage", "reset high-speed"], 5)
        d["fix"] = "mount"
        return d

    real = _realpath(dev) if dev else ""
    devname = os.path.basename(real) if real else ""
    kern = _kernel_lines([devname] if devname else ["EXT4-fs", "ntfs", "exfat"], 6)
    joined = " ".join(kern + _unit_error(t)).lower()
    if re.search(r"fsck|dirty|structure needs cleaning|corrupt|needs_recovery|error", joined):
        d["cause"] = ("The disk is connected but its filesystem has errors, so it won't mount. "
                      f"Repair it with: sudo fsck -y {real or spec} (while unmounted), then mount it.")
    elif "wrong fs type" in joined or "unknown filesystem" in joined:
        d["cause"] = (f"The disk is connected but /etc/fstab says it's {fstype}, and that doesn't match "
                      "the disk (or the driver isn't installed).")
    else:
        d["cause"] = "The disk is connected but not mounted. Mounting it should fix it."
    d["evidence"] += [f"device {real or spec} is present"] + kern + _unit_error(t)
    if power:
        d["evidence"].append(power)
    d["fix"] = "mount"
    return d


def mount_now(target: str, remount: bool) -> tuple[bool, str]:
    if remount:
        _drv(SUDO + ["umount", "-l", target], 20)
    rc, out = _drv(SUDO + ["mount", target], 60)
    if rc == 0 and _mount_state(target) == "ok":
        return True, f"✅ {target} is mounted."
    if "password is required" in out or "a terminal is required" in out:
        out = "the bot isn't allowed to mount (needs root or passwordless sudo for mount)"
    return False, f"❌ mount {target} failed: {out[-400:]}"


# =============================================================
# 🐳 containers
# =============================================================
# One shared read of every container. autodiag (every 60 s), the Hermes watch (every 60 s) and the
# Plex check (every 30 s) all ask; each docker CLI call costs a Pi 4 about 50-150 ms of CPU, so they
# share one snapshot for SNAPSHOT_SECONDS, and the Pi's own containers are read from the Docker
# socket (docker_api) instead of starting `docker` at all. The media PC is still read over the CLI.
SNAPSHOT_SECONDS = 20
_snap_lock = threading.Lock()
_snap: tuple[float, list[dict]] | None = None


def _host_inspect(label: str, argv: list[str]) -> list[dict]:
    if argv == ["docker"]:
        import docker_api
        try:
            return docker_api.inspect_all()
        except docker_api.Unavailable:
            pass  # no socket access here: same answer from the CLI
    rc, names = _run(argv + ["ps", "-a", "--format", "{{.Names}}"], 20)
    if rc != 0:
        raise RuntimeError(f"Could not query Docker on {label}: {names.strip() or 'command failed'}")
    if not names.strip():
        return []
    rc, out = _run(argv + ["inspect"] + names.split(), 30)
    if rc != 0:
        raise RuntimeError(f"Could not inspect containers on {label}: {out.strip() or 'command failed'}")
    try:
        return json.loads(out)
    except ValueError as e:
        raise RuntimeError(f"Invalid Docker inspect response on {label}: {e}") from e


def _inspect_all_now() -> list[dict]:
    import media_host
    hosts = media_host.hosts() if DOCKER == "docker" else [("", [DOCKER])]
    out_all = []
    for label, argv in hosts:
        out_all += _host_inspect(label, argv)
    return out_all


def inspect_all(max_age: float | None = None) -> list[dict]:
    """Every container on the Pi and, with MEDIA_HOST set, the media PC (docker inspect data).
    A read younger than max_age seconds (default SNAPSHOT_SECONDS) is reused; 0 reads afresh."""
    global _snap
    age = SNAPSHOT_SECONDS if max_age is None else max_age
    with _snap_lock:
        if _snap and age > 0 and time.monotonic() - _snap[0] < age:
            return list(_snap[1])
        data = _inspect_all_now()
        _snap = (time.monotonic(), data)
        return list(data)


def invalidate() -> None:
    """Forget the shared snapshot (after a container was restarted)."""
    global _snap
    with _snap_lock:
        _snap = None


def container_state(name: str) -> tuple[bool, str] | None:
    """(running, container id) of this Pi container, from the Docker socket; (False, "") when it
    doesn't exist, None when the socket can't answer. A recreated container (compose up after its
    definition changed, an image update) has a new id; a restarted one keeps its id."""
    import docker_api
    if DOCKER != "docker":
        return None
    try:
        c = docker_api.inspect(name)
    except docker_api.Unavailable:
        return None
    if not c:
        return False, ""
    return bool((c.get("State") or {}).get("Running")), c.get("Id") or ""


def container_running(name: str) -> bool | None:
    """Is this Pi container running? From the Docker socket; None when the socket can't answer."""
    st = container_state(name)
    return None if st is None else st[0]


def _retired() -> set[str]:
    """Offsite box only: the Pi's qBittorrent container isn't used, so it stopping is no problem."""
    try:
        import torrent2
        if torrent2.offsite_only():
            return {_env("QBIT_CONTAINER", "qbittorrent") or "qbittorrent"}
    except Exception:  # noqa: BLE001
        pass
    return set()


def _expected(c: dict) -> bool:
    name = c.get("Name", "").lstrip("/")
    policy = (c.get("HostConfig", {}).get("RestartPolicy") or {}).get("Name", "no")
    return name not in IGNORE | _retired() and policy in ("always", "unless-stopped", "on-failure")


def container_logs(name: str, n: int = 40) -> str:
    _, out = _run(_dk(name) + ["logs", "--tail", str(n), name], 20)
    return redact(out)


def diagnose_container(c: dict, missing_mounts: set[str], restarts_grew: bool) -> dict:
    name = c.get("Name", "").lstrip("/")
    st = c.get("State", {})
    code = st.get("ExitCode")
    limit = (c.get("HostConfig", {}) or {}).get("Memory") or 0
    d = {"key": f"ctr:{name}", "kind": "container", "name": name, "title": f"Container stopped: {name}",
         "cause": "", "evidence": [], "fix": "restart", "drive": None}
    if st.get("Restarting") or restarts_grew:
        d["title"] = f"Container crash-looping: {name}"

    binds = [m.get("Source", "") for m in c.get("Mounts", []) if m.get("Type") == "bind"]
    for mnt in sorted(missing_mounts, key=len, reverse=True):
        hit = [b for b in binds if (b.rstrip("/") + "/").startswith(mnt + "/")]
        if hit:
            d["drive"] = mnt
            d["cause"] = f"Its folder {hit[0]} is on {mnt}, which is missing. Fix that drive, then restart it."
            break

    logs = container_logs(name, 60)
    log_hits = []
    for pat, why in LOG_PATTERNS:
        for ln in logs.splitlines():
            if re.search(pat, ln, re.I):
                log_hits.append((why, _short_line(ln.strip())))
                break

    if not d["cause"]:
        if st.get("OOMKilled"):
            mb = f" ({limit // 2**20} MB)" if limit else ""
            d["cause"] = (f"It ran out of memory and was killed: it hit its mem_limit{mb}. Raise mem_limit "
                          "for it in docker-compose.yml, or find what made it use so much.")
        elif st.get("Error"):
            d["cause"] = f"Docker couldn't start it: {st['Error']}"
        elif code == 137:
            d["cause"] = ("It was force-killed (exit 137): the Pi ran out of memory, or it didn't stop in "
                          "time when asked to.")
            oom = _kernel_lines(["Out of memory", "oom-kill", "Killed process"], 3)
            d["evidence"] += oom
        elif code == 139:
            d["cause"] = "It crashed with a segfault (exit 139), usually a bad image update. Restart it; if it repeats, pin the previous image."
        elif code in (0, 143) and not st.get("Restarting"):
            d["cause"] = ("It stopped cleanly (exit %s): someone ran docker stop / compose down, or an "
                          "update didn't bring it back." % code)
        elif log_hits:
            d["cause"] = f"It crashed (exit {code}): {log_hits[0][0]}."
        else:
            d["cause"] = f"It crashed (exit {code}). See the logs for why."

    d["evidence"].append(f"status {st.get('Status')} · exit {code} · restarts {c.get('RestartCount', 0)}"
                         + (f" · stopped {_local(st['FinishedAt'])}"
                            if st.get("FinishedAt", "").startswith("2") else ""))
    for why, ln in log_hits[:3]:
        d["evidence"].append(f"log: {ln}")
    return d


def _local(iso: str) -> str:
    """Docker's UTC timestamp on the Pi's clock: "2026-12-25 08:39:00"."""
    t = calendar.timegm(time.strptime(iso[:19], "%Y-%m-%dT%H:%M:%S"))
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t))


def restart_container(name: str, media: bool | None = None) -> tuple[bool, str]:
    """Restart a container. media=True/False picks the machine (a 🐳 button knows it); None goes by
    the name (MEDIA_CONTAINERS), which can't tell apart two containers with the same name."""
    rc, out = _run(_dk(name, media) + ["restart", name], 90)
    invalidate()
    if rc != 0:
        return False, f"❌ restart {name} failed: {redact(out)[-400:]}"
    time.sleep(4)
    rc, run = _run(_dk(name, media) + ["inspect", "-f", "{{.State.Running}}", name], 10)
    return (True, f"✅ {name} restarted and is running.") if run.strip() == "true" else \
        (False, f"⚠️ {name} restarted but stopped again. Tap 📜 Logs.")


# =============================================================
# 🔎 one full check
# =============================================================
LOOP_WINDOW = 5      # checks of restart history kept per container
LOOP_RESTARTS = 3    # this many restarts within LOOP_WINDOW checks = crash-looping


def _host_id(label: str) -> str:
    return "media" if label == "media PC" else "pi"


def _ctr_host(name: str) -> str:
    """'media' or 'pi': the machine a container (by name) runs on."""
    import media_host
    return "media" if media_host.on_media(name) else "pi"


def _inspect_hosts() -> tuple[list[dict], dict[str, str]]:
    """(containers, {host label: error}) — one machine that can't be read doesn't hide the other."""
    try:
        return inspect_all(), {}
    except RuntimeError:
        pass
    import media_host
    hosts = media_host.hosts() if DOCKER == "docker" else [("", [DOCKER])]
    out, failed = [], {}
    for label, argv in hosts:
        try:
            out += _host_inspect(label, argv)
        except RuntimeError as e:
            failed[label or "Pi"] = str(e)
    return out, failed


def _history(prev) -> list[int]:
    """Earlier restart counts of one container, oldest first (old state files kept one number)."""
    return [int(x) for x in prev] if isinstance(prev, list) else [int(prev)]


def _run_checks(prev: dict) -> tuple[list[dict], dict, int, int]:
    """Returns (problems, restart_counts, n_mounts, n_containers). A machine that can't be read is
    one "host" problem; its "unchecked" list says which earlier problems we couldn't look at."""
    import media_host
    failed: dict[str, list] = {}       # host label → [errors, unchecked scopes]
    try:
        entries = fstab_entries()
    except RuntimeError as e:          # the media PC's drives (fstab is only read remotely over SSH)
        entries = []
        failed.setdefault("media PC", [[], []])
        failed["media PC"][0].append(str(e))
        failed["media PC"][1].append("drives")
    states = {e["target"]: _mount_state(e["target"]) for e in entries}
    problems = [diagnose_mount(e, states[e["target"]], entries) for e in entries if states[e["target"]] != "ok"]
    missing = {t for t, s in states.items() if s != "ok"}

    allc, down = _inspect_hosts()
    for label, err in down.items():
        failed.setdefault(label, [[], []])
        failed[label][0].append(err)
        failed[label][1].append(f"ctr:{_host_id(label)}")

    counts = {}
    cs = [c for c in allc if _expected(c)]
    for c in cs:
        name = c.get("Name", "").lstrip("/")
        rc = int(c.get("RestartCount") or 0)
        hist = _history(prev.get(name, rc))
        if rc < hist[-1]:
            hist = [rc]                # recreated (new container): its count starts again
        counts[name] = (hist + [rc])[-LOOP_WINDOW:]
        st = c.get("State", {})
        # crash-looping: 2+ restarts since the last check, or LOOP_RESTARTS within the window
        # (one that runs ~40 s between crashes is running at every check and restarts 1-2 a minute)
        grew = rc - hist[-1] >= 2 or rc - hist[0] >= LOOP_RESTARTS
        if not st.get("Running") or st.get("Restarting") or grew:
            problems.append(diagnose_container(c, missing, grew))
    # keep the history of containers on a machine we couldn't read this time
    unread = {s for _, scopes in failed.values() for s in scopes}
    for name, v in prev.items():
        if name not in counts and f"ctr:{_ctr_host(name)}" in unread:
            counts[name] = v

    # a container that's down because of a missing drive is reported under the drive
    for p in problems:
        if p["kind"] == "mount":
            p["affected"] = [q["name"] for q in problems if q.get("drive") == p["name"]]
    problems = [p for p in problems if not p.get("drive") or p["drive"] not in missing]
    for label, (errs, scopes) in failed.items():
        problems.append(_host_problem(label, "; ".join(errs), scopes))
    return problems, counts, len(entries), len(cs)


def _host_problem(host: str, cause: str, unchecked: list[str]) -> dict:
    what = {"drives": "Drive checks", "ctr:pi": "Container checks on the Pi",
            "ctr:media": "Container checks on the media PC"}
    return {"key": f"host:{host}", "kind": "host", "name": host,
            "title": f"{host} diagnostics unavailable", "cause": cause,
            "evidence": [f"{what[s]} did not complete." for s in unchecked], "fix": None,
            "unchecked": unchecked}


def run_checks(prev: dict) -> tuple[list[dict], dict, int, int]:
    """Return an explicit host problem when remote evidence cannot be collected."""
    try:
        return _run_checks(prev)
    except RuntimeError as e:
        import media_host
        host = "media PC" if media_host.remote() else "Pi"
        return [_host_problem(host, str(e), ["drives", "ctr:pi", "ctr:media"])], dict(prev), 0, 0


def _unchecked(key: str, problems: list[dict]) -> bool:
    """Was this earlier problem on a machine this check couldn't read? Then it isn't fixed."""
    scopes = {s for p in problems if p["kind"] == "host" for s in p.get("unchecked", ())}
    if key.startswith("mnt:"):
        return "drives" in scopes
    if key.startswith("ctr:"):
        return f"ctr:{_ctr_host(key[4:])}" in scopes
    return False


# =============================================================
# 📨 messages
# =============================================================
_keys: dict[str, dict] = {}   # short id → problem (for buttons)


def _kb(p: dict) -> InlineKeyboardMarkup:
    k = _kid(p["key"])
    _keys[k] = p
    rows = []
    if p["kind"] == "mount":
        rows.append([InlineKeyboardButton("🔌 Remount" if p["fix"] == "remount" else "🔌 Mount now",
                                          callback_data=f"ad:mt:{k}")])
    elif p["kind"] == "container":
        rows.append([InlineKeyboardButton("🔄 Restart", callback_data=f"ad:rs:{k}"),
                     InlineKeyboardButton("📜 Logs", callback_data=f"ad:lg:{k}")])
    rows.append([InlineKeyboardButton("🔵 Explain (free)", callback_data=f"ad:lx:{k}"),
                 InlineKeyboardButton("🟠 Ask Claude", callback_data=f"ad:ai:{k}")])
    rows.append([InlineKeyboardButton("🔁 Check again", callback_data="ad:ck")])
    rows.append([InlineKeyboardButton("🔕 Mute 24h", callback_data=f"ad:mu:{k}")])
    return InlineKeyboardMarkup(rows)


def _render(p: dict, since: float | None = None) -> str:
    icon = "💽" if p["kind"] == "mount" else "🐳" if p["kind"] == "container" else "🛰"
    out = [f"🩺 {icon} <b>{_esc(p['title'])}</b>"]
    if since:
        out[0] += f"  <i>(for {_ago(since)})</i>"
    out += ["", f"<b>Likely cause:</b> {_esc(p['cause'])}"]
    if p.get("affected"):
        out.append(f"<b>Also down because of this:</b> {_esc(', '.join(p['affected']))}")
    ev = [e for e in p["evidence"] if e]
    if ev:
        out += ["", "<b>What I checked:</b>"] + [f"• <code>{_esc(e)}</code>" for e in ev[:8]]
    return "\n".join(out)[:4000]


def _plain(p: dict) -> str:
    lines = [p["title"], f"Likely cause (automatic guess): {p['cause']}"]
    if p.get("affected"):
        lines.append(f"Also down because of this: {', '.join(p['affected'])}")
    lines += [f"- {e}" for e in p["evidence"] if e]
    return "\n".join(lines)


async def _send(bot, text: str, kb=None) -> bool:
    """Send to the owner. True when Telegram took it (False: logged, the caller may retry)."""
    try:
        await bot.send_message(OWNER_ID, text, parse_mode="HTML", reply_markup=kb,
                               disable_web_page_preview=True)
        return True
    except TelegramError as e:
        print(f"[autodiag] send failed: {e}")
        return False


def _merge_mutes(muted: dict) -> None:
    """Add 🔕 Mute taps saved to disk since this check loaded its state (the check runs for seconds)."""
    for key, until in (_load().get("muted") or {}).items():
        muted[key] = max(muted.get(key, 0), until)


# =============================================================
# ⏱ background job
# =============================================================
async def watch_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    state = _load()
    incidents = state.setdefault("incidents", {})
    muted = state.setdefault("muted", {})
    try:
        problems, counts, _, _ = await asyncio.to_thread(run_checks, state.get("restarts", {}))
    except Exception as e:  # noqa: BLE001
        print(f"[autodiag] check failed: {type(e).__name__}: {e}")
        return
    state["restarts"] = counts
    _merge_mutes(muted)
    now = time.time()
    seen = set()
    for p in problems:
        key = p["key"]
        seen.add(key)
        inc = incidents.setdefault(key, {"since": now, "count": 0, "notified": 0})
        inc["count"] += 1
        if inc["count"] < 2 or muted.get(key, 0) > now:
            continue      # must fail twice in a row (an update recreates containers)
        if not inc["notified"] or now - inc["notified"] > REMIND:
            kind = "hermes_storage" if p["kind"] == "mount" else "hermes_crash"
            if _alert_log and inc.get("noted", 0) <= inc["notified"]:
                # one history entry, whoever delivers it (Hermes or the plain alert), not one per retry
                _alert_log.note("diag", _plain(p), kind)
                inc["noted"] = now
            if _hermes and await _hermes.take_over(context.application, kind, _plain(p), f"autodiag:{key}",
                                                   _render(p, inc["since"]), _kb(p)):
                inc["notified"] = now
                continue      # Hermes reports instead (plain alert if it can't)
            # marked notified only once delivered: a failed send is tried again next check
            if await _send(context.bot, _render(p, inc["since"]), _kb(p)):
                inc["notified"] = now
                if _hermes:
                    _hermes.notify_problem(context.application, kind, _plain(p), key=f"autodiag:{key}")
    for key in list(incidents):
        if key not in seen and not _unchecked(key, problems):
            inc = incidents.pop(key)
            if inc.get("notified"):
                name = key.split(":", 1)[1]
                if _alert_log:
                    _alert_log.note("diag", f"Fixed: {name} is back (was down {_ago(inc['since'])})")
                await _send(context.bot, f"✅ <b>Fixed:</b> <code>{_esc(name)}</code> is back "
                                         f"(was down {_ago(inc['since'])}).")
    _merge_mutes(muted)        # a tap made while the alerts above were sending
    for key in [k for k, v in muted.items() if v < now]:
        muted.pop(key)
    _save(state)


# =============================================================
# 🎛 /diag + buttons
# =============================================================
def _is_owner(update: Update) -> bool:
    u = update.effective_user
    return bool(OWNER_ID) and u is not None and u.id == OWNER_ID


async def _report(bot) -> None:
    invalidate()  # /diag asked by hand: read the containers afresh
    problems, _, n_m, n_c = await asyncio.to_thread(run_checks, _load().get("restarts", {}))
    if not problems:
        await _send(bot, f"🩺 <b>All good.</b> {n_m} drive(s) mounted, {n_c} container(s) running.")
        return
    await _send(bot, f"🩺 <b>{len(problems)} problem(s) found</b>")
    for p in problems:
        await _send(bot, _render(p), _kb(p))


async def diag_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_owner(update):
        return
    await context.bot.send_chat_action(update.effective_chat.id, "typing")
    await _report(context.bot)


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not _is_owner(update):
        await q.answer("Owner only", show_alert=True)
        return
    parts = q.data.split(":")
    action, k = parts[1], (parts[2] if len(parts) > 2 else "")
    if action == "ck":
        await q.answer("Checking…")
        await _report(context.bot)
        return
    p = _keys.get(k)
    if not p:
        await q.answer("That alert is old. Run /diag again.", show_alert=True)
        return
    if action == "mt":
        await q.answer("Mounting…")
        ok, msg = await asyncio.to_thread(mount_now, p["name"], p["fix"] == "remount")
        await _send(context.bot, _esc(msg))
    elif action == "rs":
        await q.answer("Restarting…")
        ok, msg = await asyncio.to_thread(restart_container, p["name"])
        await _send(context.bot, _esc(msg))
    elif action == "lg":
        await q.answer()
        logs = await asyncio.to_thread(container_logs, p["name"], 40)
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔵 Summarize logs (free)",
                                                         callback_data=f"ad:sl:{k}")]])
        await _send(context.bot, f"📜 <b>{_esc(p['name'])}</b> (last 40 lines)\n<pre>{_esc(logs[-3500:]) or '(empty)'}</pre>", kb)
    elif action in ("lx", "sl"):
        await q.answer("Asking the local AI…")
        context.application.create_task(_local_ai(context.bot, q.message.chat.id, p, action))
    elif action == "mu":
        state = _load()
        state.setdefault("muted", {})[p["key"]] = time.time() + 86400
        _save(state)
        await q.answer("Muted for 24 hours")
    elif action == "ai":
        await q.answer()
        try:
            import claude_chat
        except Exception:  # noqa: BLE001
            await _send(context.bot, "🟠 Claude isn't set up (see /claude).")
            return
        prompt = ("The bot's auto-diagnosis found this problem on the Pi:\n\n" + _plain(p) +
                  "\n\nThe cause above is a guess from simple checks. Confirm the real cause with "
                  "read-only commands first, explain it briefly, then propose the fix and ask before "
                  "changing anything.")
        err = await claude_chat.start_task(context.application, context.bot, q.message.chat.id, prompt)
        if err:
            await _send(context.bot, _esc(err))


async def _local_ai(bot, chat_id: int, p: dict, action: str) -> None:
    try:
        import local_ai
    except Exception:  # noqa: BLE001
        await _send(bot, "🔵 The local AI module isn't installed (local_ai.py).")
        return
    if action == "sl":
        logs = await asyncio.to_thread(container_logs, p["name"], 150)
        prompt = (f"These are the last log lines of the Docker container '{p['name']}' on the Pi. "
                  "In 3-6 short lines: what is it doing, what went wrong (quote the key line), "
                  f"and what to try.\n\n{logs[-12000:]}")
    else:
        prompt = ("The bot's automatic checks found this problem on the Pi. Explain in simple words "
                  "what it means and give the 2-3 most likely fixes, most likely first. Keep it short.\n\n"
                  + _plain(p))
    t0 = time.time()
    try:
        text, source = await local_ai.ask(prompt)
        await local_ai.send_answer(bot, chat_id, text, source, time.time() - t0)
    except Exception as e:  # noqa: BLE001
        await _send(bot, f"🔵 Local AI unavailable: {_esc(str(e))}")


def register(app) -> None:
    app.add_handler(CallbackQueryHandler(on_callback, pattern=r"^ad:"))
    app.add_handler(CommandHandler(["diag", "diagnose"], diag_cmd))
    if app.job_queue and INTERVAL > 0 and OWNER_ID:
        app.job_queue.run_repeating(watch_job, interval=INTERVAL, first=30, name="autodiag")
    state = f"every {INTERVAL}s" if INTERVAL > 0 and OWNER_ID else "manual only (/diag)"
    print(f"✅ /diag registered  (auto-diagnose {state}, ignoring {', '.join(sorted(IGNORE)) or 'nothing'})")
