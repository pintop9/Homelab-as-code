#!/usr/bin/env python3
"""pi_step_run.py: run ONE root step from scripts/steps/steps.tsv, asked for by the bot after your tap.

Installed by `sudo bash scripts/install-pi-steps.sh` as a root-owned copy in /usr/local/lib/pi-steps/
and started by systemd for each connection to /run/pi-steps.sock (pi-steps.socket, Accept=yes,
only the repo owner's account may connect). Protocol, one line in:

    run <step id> <40-hex commit>      the bot sends this after your Run tap
                                       (a step id from steps.tsv, or file-… for an installer a merge
                                       changed, below)
    check                              "OK ready" (the bot's /steps shows whether the runner is installed)

and lines out: the step's output as it runs, then one last line `RESULT <exit code> <seconds>` (or
`ERR <reason>` when it refused). Nothing the client sends becomes a command:

  * the step must be in steps.tsv AS COMMITTED at that commit (git show, never the working copy),
    with host "pi";
  * the commit must be the checkout's HEAD (the bot asks again when main moved on), and tracked
    files must have no local edits, so what runs is exactly what was merged;
  * a step's command is a repo script with fixed flags, or `systemctl restart <unit>` /
    `systemctl daemon-reload`, nothing else; stdin is /dev/null;
  * one step at a time, and never while pi-deploy.sh is running (it waits up to 15 min).

Installers a merge changed (file-… ids): a merge that changes scripts/install-*.sh or
scripts/ci/install-*.sh is asked about even without a row, as `sudo bash <that file>` with no flags.
The id names the file (file-install-foo = scripts/install-foo.sh, file-ci-install-foo =
scripts/ci/install-foo.sh), the file must be in the repo at that commit, and a file that has a row in
steps.tsv runs only as that row (with its flags). NEVER_FILES are never run this way. Every
install*.sh is owner-merge only (ai-review gate PROTECTED), so a PR can't change one and merge by itself.

Every run is logged in LOG_DIR (root only): <time>-<id>.log with the full output, and one line in
audit.log. The bot shows you only the last lines, with anything that looks like a secret hidden.

Config: /etc/pi-steps.conf (written by the installer, root only): REPO=<checkout> OWNER=<user>
LOG_DIR=/var/log/pi-steps. PI_STEPS_CONF points elsewhere (tests). No other setting.
"""
from __future__ import annotations

import fcntl
import os
import signal
import threading
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

CATALOG = "scripts/steps/steps.tsv"
HOSTS = ("pi", "env", "wsl", "windows", "linux", "manual")
PC_KINDS = ("wsl", "windows", "linux", "manual")   # these may name one PC: wsl@pad, linux@gaming
PC_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,15}$")
ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,47}$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
UNIT_RE = re.compile(r"^[A-Za-z0-9@_.-]{1,80}\.service$|^[A-Za-z0-9@_.-]{1,80}$")
ARG_RE = re.compile(r"^[A-Za-z0-9_./=:,@+-]{1,120}$")
DEPLOY_WAIT = 15 * 60
FILE_RE = re.compile(r"^scripts/(ci/)?install-[a-z0-9-]+\.sh$")
FILE_MINUTES = 50
# installers a merge may change that are never run from a tap, and why
NEVER_FILES = {
    "scripts/install-pc-remote.sh": "it prints the PC's token",
    "scripts/ci/install-gate-claude.sh": "it signs in at the keyboard",
    "scripts/ci/install-gate-codex.sh": "it signs in at the keyboard",
}
# git as root in a checkout the owner can write: never run anything its config names
GIT_SAFE = ["-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-c", "diff.external=",
            "-c", "core.pager=cat", "-c", "core.untrackedCache=false"]


class Refused(Exception):
    pass


# ---------------------------------------------------------------------------------------------
# catalog (the bot imports these too)

def parse_host(host: str) -> tuple[str, str] | None:
    """'wsl@pad' → ('wsl', 'pad'), 'windows' → ('windows', ''), 'pi' → ('pi', ''); None if not valid."""
    kind, _, pc = host.partition("@")
    if kind not in HOSTS or ("@" in host and (kind not in PC_KINDS or not PC_RE.match(pc))):
        return None
    return kind, pc


def parse_catalog(text: str) -> dict[str, dict]:
    """steps.tsv → {id: {id, host, pc, when, minutes, command, title, undo}}. Bad rows are skipped.
    host is the kind (pi, env, wsl, windows, linux, manual); pc is the one PC a row names ('' = any)."""
    steps: dict[str, dict] = {}
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) != 7:
            continue
        sid, host, when, minutes, command, title, undo = (p.strip() for p in parts)
        hp = parse_host(host)
        if not ID_RE.match(sid) or sid.startswith("file-") or not hp or sid in steps:
            continue
        try:
            mins = max(1, min(int(minutes), 120))
        except ValueError:
            continue
        if when not in ("", "-"):
            try:
                re.compile(when)
            except re.error:
                continue
        steps[sid] = {"id": sid, "host": hp[0], "pc": hp[1], "when": "" if when == "-" else when, "minutes": mins,
                      "command": command, "title": title, "undo": undo}
    return steps


def steps_for_changes(steps: dict[str, dict], files: list[str]) -> list[str]:
    """Ids whose `when` regex matches any changed file, in catalog order."""
    out = []
    for sid, st in steps.items():
        if st["when"] and any(re.search(st["when"], f) for f in files):
            out.append(sid)
    return out


def file_id(path: str) -> str | None:
    """scripts/install-foo.sh → file-install-foo, scripts/ci/install-foo.sh → file-ci-install-foo;
    None for any other file and for NEVER_FILES."""
    if not FILE_RE.match(path) or path in NEVER_FILES:
        return None
    sid = "file-" + path[len("scripts/"):-len(".sh")].replace("/", "-")
    return sid if ID_RE.match(sid) else None


def file_path(sid: str) -> str | None:
    if sid.startswith("file-ci-install-"):
        path = "scripts/ci/" + sid[len("file-ci-"):] + ".sh"
    elif sid.startswith("file-install-"):
        path = "scripts/" + sid[len("file-"):] + ".sh"
    else:
        return None
    return path if file_id(path) == sid else None


def _row_scripts(steps: dict[str, dict]) -> set[str]:
    return {st["command"].split()[0] for st in steps.values()
            if st["host"] == "pi" and st["command"] and not st["command"].startswith("systemctl")}


def file_step(steps: dict[str, dict], sid: str) -> dict | None:
    """The step for an installer a merge changed, or None (not an installer id, never-run, or it has
    a row in steps.tsv: then only the row runs it)."""
    path = file_path(sid)
    if not path or path in _row_scripts(steps):
        return None
    return {"id": sid, "host": "pi", "pc": "", "when": "", "minutes": FILE_MINUTES, "command": path,
            "title": f"Re-run {path}: this merge changed it",
            "undo": "See the script's own usage lines (most have --remove)", "file": True}


def step_for(steps: dict[str, dict], sid: str) -> dict | None:
    """A step by id: a row of steps.tsv, or an installer (file-…)."""
    return steps.get(sid) or file_step(steps, sid)


def asks_for_changes(steps: dict[str, dict], files: list[str]) -> list[str]:
    """What a merge that changed `files` asks for: matching rows, then each changed installer that
    has no row."""
    ids = steps_for_changes(steps, files)
    for f in files:
        sid = file_id(f)
        if sid and sid not in ids and file_step(steps, sid):
            ids.append(sid)
    return ids


def pi_argv(command: str, repo: Path) -> list[str]:
    """The argv for a host-pi step's command; Refused if it isn't one of the allowed shapes."""
    try:
        words = shlex.split(command)
    except ValueError as e:
        raise Refused(f"bad command: {e}") from None
    if not words:
        raise Refused("empty command")
    if words[0] == "systemctl":
        if words[1:] == ["daemon-reload"]:
            return ["/usr/bin/systemctl", "daemon-reload"]
        if len(words) == 3 and words[1] == "restart" and UNIT_RE.match(words[2]):
            return ["/usr/bin/systemctl", "restart", words[2]]
        raise Refused("only systemctl restart <unit> or daemon-reload")
    script = words[0]
    if script.startswith("/") or ".." in script.split("/") or not re.match(r"^[A-Za-z0-9_./-]+\.(sh|py)$", script):
        raise Refused("command must be a repo script (.sh or .py)")
    for a in words[1:]:
        if not ARG_RE.match(a):
            raise Refused(f"argument not allowed: {a!r}")
    path = repo / script
    runner = "/bin/bash" if script.endswith(".sh") else "/usr/bin/python3"
    return [runner, str(path), *words[1:]]


_SECRET_RES = [
    re.compile(r"(?i)((?:secret|token|password|passwd|api[_-]?key|private[_-]?key)[^\s=:]*\s*[=:]\s*)\S+"),
    re.compile(r"(?<![A-Za-z0-9_+/-])[A-Za-z0-9_+-]{32,}={0,2}(?![A-Za-z0-9_+/-])"),
]


def redact(text: str) -> str:
    """Hide what looks like a secret: NAME=value for secret-ish names, and long token-like strings
    (a 40-hex commit id stays readable)."""
    text = _SECRET_RES[0].sub(lambda m: m.group(1) + "«hidden»", text)
    return _SECRET_RES[1].sub(lambda m: m.group(0) if SHA_RE.match(m.group(0)) else "«hidden»", text)


# ---------------------------------------------------------------------------------------------
# the runner

def load_conf() -> dict[str, str]:
    path = os.environ.get("PI_STEPS_CONF", "/etc/pi-steps.conf")
    conf = {}
    try:
        for line in Path(path).read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                conf[k.strip()] = v.strip()
    except OSError:
        raise Refused(f"no config {path}: run sudo bash scripts/install-pi-steps.sh") from None
    for k in ("REPO", "OWNER", "LOG_DIR"):
        if not conf.get(k):
            raise Refused(f"{k} missing in {path}")
    return conf


def git(repo: Path, *args: str, check: bool = True, as_user: str = "", binary: bool = False) -> subprocess.CompletedProcess:
    """git with safe flags. as_user: run it as the checkout's owner when we're root, for a command
    that may run the repo's own filters (diff against the working tree), so they never run as root.
    binary: stdout as bytes (raw objects)."""
    cmd = ["git", "-c", f"safe.directory={repo}", *GIT_SAFE, "-C", str(repo), *args]
    if as_user and os.geteuid() == 0:
        cmd = ["/usr/sbin/runuser", "-u", as_user, "--", *cmd]
    env = {"PATH": "/usr/bin:/bin", "HOME": "/nonexistent", "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}
    p = subprocess.run(cmd, capture_output=True, text=not binary, timeout=60, env=env, stdin=subprocess.DEVNULL)
    if check and p.returncode != 0:
        err = p.stderr.decode("utf-8", "replace") if binary else p.stderr
        raise Refused(f"git {args[0]} failed: {err.strip()[:200]}")
    return p


def tree_dirty(repo: Path, owner: str = "") -> bool:
    """True when tracked files differ from HEAD. Runs as the checkout's owner when we're root, since
    this diff can run the repo's own filters. A git that can't tell (say, the owner can't read the
    checkout) is refused, never taken as clean. A file git was told not to look at (assume-unchanged,
    skip-worktree) counts as edited, and the checkout's own config can't relax how git spots changes."""
    flags = git(repo, "ls-files", "-v", check=False, as_user=owner)
    if flags.returncode != 0:
        raise Refused(f"couldn't check the checkout for local edits: {flags.stderr.strip()[:200]}")
    hidden = [ln[2:] for ln in flags.stdout.splitlines() if ln[:1].islower() or ln[:1] == "S"]
    if hidden:
        raise Refused(f"git is told to skip changes to {hidden[0]}"
                      f"{f' and {len(hidden) - 1} more' if len(hidden) > 1 else ''}: what would run may not be what "
                      "was merged (git update-index --no-assume-unchanged --no-skip-worktree)")
    p = git(repo, "-c", "core.ignoreStat=false", "-c", "core.trustctime=true", "-c", "core.checkStat=default",
            "diff", "--no-ext-diff", "--no-textconv", "--quiet", "HEAD", check=False, as_user=owner)
    if p.returncode not in (0, 1):
        raise Refused(f"couldn't check the checkout for local edits: {p.stderr.strip()[:200]}")
    return p.returncode == 1


def check_step(repo: Path, sid: str, sha: str, owner: str = "") -> tuple[dict, list[str]]:
    """Everything that must hold before a step runs. Returns (step, argv)."""
    if not ID_RE.match(sid):
        raise Refused("bad step id")
    if not SHA_RE.match(sha):
        raise Refused("bad commit")
    head = git(repo, "rev-parse", "HEAD").stdout.strip()
    if head != sha:
        raise Refused(f"main moved on (now {head[:7]}): ask again from /steps")
    if tree_dirty(repo, owner):
        raise Refused("tracked files have local edits on the Pi: what would run isn't what was merged")
    steps = parse_catalog(git(repo, "show", f"{sha}:{CATALOG}").stdout)
    st = step_for(steps, sid)
    if not st:
        raise Refused(f"{sid} is not in {CATALOG} at {sha[:7]} (nor an installer that may run)")
    if st["host"] != "pi":
        raise Refused(f"{sid} is not a Pi step ({st['host']})")
    argv = pi_argv(st["command"], repo)
    if argv[0] != "/usr/bin/systemctl":
        rel = st["command"].split()[0]
        if git(repo, "cat-file", "-e", f"{sha}:{rel}", check=False).returncode != 0:
            raise Refused(f"{rel} is not in the repo at {sha[:7]}")
    return st, argv


def deploy_running() -> bool:
    me = os.getpid()
    for p in Path("/proc").iterdir():
        if not p.name.isdigit() or int(p.name) == me:
            continue
        try:
            cmd = (p / "cmdline").read_bytes()
        except OSError:
            continue
        if _is_deploy(cmd):
            return True
    return False


def _is_deploy(cmdline: bytes) -> bool:
    """pi-deploy.sh itself running (as the program, or bash/sh running it), not a tail or grep of it."""
    argv = [a for a in cmdline.split(b"\0") if a]
    if not argv:
        return False
    name = os.path.basename
    if name(argv[0]) == b"pi-deploy.sh":
        return True
    if name(argv[0]) in (b"bash", b"sh"):
        script = next((a for a in argv[1:] if not a.startswith(b"-")), b"")
        return name(script) == b"pi-deploy.sh"
    return False


def run(line: str, out, conf: dict[str, str] | None = None) -> int:
    """Handle one request line; write answer lines to `out` (a text stream). Returns the exit code."""
    def say(s: str) -> None:
        try:
            out.write(s.rstrip("\n") + "\n")
            out.flush()
        except (BrokenPipeError, OSError):
            pass   # the bot went away (restart): the step goes on, the log keeps it

    words = line.split()
    try:
        conf = conf or load_conf()
        repo = Path(conf["REPO"])
        if words == ["check"]:
            say("OK ready")
            return 0
        if len(words) != 3 or words[0] != "run":
            raise Refused("expected: run <id> <commit>")
        st, argv = check_step(repo, words[1], words[2], conf.get("OWNER", ""))
    except Refused as e:
        say(f"ERR {e}")
        return 2

    logdir = Path(conf["LOG_DIR"])
    logdir.mkdir(parents=True, exist_ok=True)
    os.chmod(logdir, 0o700)
    lock = open(logdir / ".lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock.close()
        say("ERR another step is running: try again when it's done")
        return 2
    try:
        return _locked_run(st, argv, words[2], repo, conf, logdir, say)
    finally:
        lock.close()


def _locked_run(st: dict, argv: list[str], sha: str, repo: Path, conf: dict, logdir: Path, say) -> int:
    waited = 0
    while deploy_running() and waited < DEPLOY_WAIT and conf.get("NO_DEPLOY_WAIT") != "1":
        if waited == 0:
            say("waiting for the running deploy to finish…")
        time.sleep(10)
        waited += 10
    if waited >= DEPLOY_WAIT:
        say("ERR a deploy has been running for 15 min: try again later")
        return 2

    stamp = time.strftime("%Y%m%d-%H%M%S")
    logf = logdir / f"{stamp}-{st['id']}.log"
    env = {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/root",
           "LANG": "C.UTF-8", "SUDO_USER": conf["OWNER"], "PI_STEP": st["id"]}
    try:
        import pwd
        pw = pwd.getpwnam(conf["OWNER"])
        env["SUDO_UID"], env["SUDO_GID"] = str(pw.pw_uid), str(pw.pw_gid)
    except (KeyError, ImportError):
        pass
    say(f"running {st['id']} at {sha[:7]}: {st['command']}")
    t0 = time.time()
    rc = 0
    with open(logf, "w") as log:
        os.chmod(logf, 0o600)
        log.write(f"# {st['id']} {sha} {' '.join(argv)}\n")
        try:
            p = subprocess.Popen(argv, cwd=repo, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, text=True, errors="replace", start_new_session=True)
            killed = threading.Event()

            def _kill() -> None:   # the time limit, even for a step that prints nothing
                killed.set()
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except OSError:
                    pass
            timer = threading.Timer(st["minutes"] * 60, _kill)
            timer.daemon = True
            timer.start()
            for chunk in iter(p.stdout.readline, ""):
                log.write(chunk)
                log.flush()
                try:
                    say(redact(chunk))
                except (BrokenPipeError, OSError):
                    pass   # the bot went away (restart): the step goes on, the log keeps it
            p.stdout.close()
            rc = p.wait()
            timer.cancel()
            if killed.is_set():
                rc = 124
                log.write(f"\n# killed after {st['minutes']} min\n")
                say(f"killed after {st['minutes']} min")
        except OSError as e:
            rc = 127
            log.write(f"# could not start: {e}\n")
    secs = int(time.time() - t0)
    with open(logdir / "audit.log", "a") as a:
        a.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')}\t{st['id']}\t{sha}\trc={rc}\t{secs}s\t{logf.name}\n")
    os.chmod(logdir / "audit.log", 0o600)
    try:
        say(f"RESULT {rc} {secs}")
    except (BrokenPipeError, OSError):
        pass
    return rc


def main() -> int:
    raw = sys.stdin.buffer.readline(300).decode("ascii", "replace").strip()
    return run(raw, sys.stdout)


if __name__ == "__main__":
    sys.exit(main())
