#!/usr/bin/env python3
"""pc_step_run.py: the PC side of /steps. Checks ONE step asked for by the bot, and runs it when it is
a root step on this PC (inside WSL, or on Omarchy).

One copy per PC and OS, root-owned in /usr/local/lib/pc-steps/, next to a copy of pi_step_run.py (the
catalog parser, redact and the step-running loop are shared):

  * Windows + WSL (pc\\install-pc-steps.ps1, Administrator PowerShell): started only by
    C:\\ProgramData\\pc-steps\\pc-step.ps1, which this PC's bot key is locked to:
        bot on the Pi --ssh pc_steps_<pc>_ed25519--> pc-step.ps1 (Windows, as Administrator)
                      --wsl.exe -u root--> pc_step_run.py run <id> <commit>
  * Omarchy (sudo bash pc/install-pc-steps.sh): the key is locked to `sudo -n /usr/local/sbin/pc-step`,
    a root-owned wrapper that starts this file with the request's words.

Commands (argv):

    check                         "OK ready <HEAD short> <pc>"
    run <step id> <40-hex>        checks the step, then:
                                    wsl / linux:  runs it here as root from a checked copy, streams its output, ends with
                                                  `RESULT <exit code> <seconds>`
                                    windows:      refused: any Windows program can be root in WSL,
                                                  so a Windows step never goes through here. The
                                                  bot sends its files to pc-step.ps1 on stdin
                                                  (bundle(), from the Pi's copy of the repo), which
                                                  runs it from an Administrators-only folder
                                  or `ERR <reason>` when it refuses.

What must hold (nothing the bot sends becomes a command):

  * the commit the card showed (the Pi's main) is in this checkout's history, and the checkout is on
    main, fully merged on GitHub (HEAD is in origin/main), with no local edits to tracked files. When
    the PC's copy is behind, it runs pc/auto-update.sh once as you (the same fast-forward it does every
    few minutes) and checks again;
  * the step is a row of scripts/steps/steps.tsv for this PC: host wsl or windows (KIND=wsl) or linux
    (KIND=linux), either for any PC or naming this one (wsl@pad = NpuLaptop only);
  * neither that row, its script nor a file its `when` names changed between the commit you saw and
    the PC's HEAD (otherwise: ask again);
  * the command is a repo script with fixed flags: .sh/.py for wsl and linux, .ps1 for windows.
  * no step runs from the checkout (you can write it, so a program running as you could swap the
    script just before it runs as root or Administrator). Its files (the script and what its
    `# pc-steps-needs:` line names) are read as root from the commit the card showed, object by object,
    each checked against its git hash, so neither the working tree nor a forged local ref decides what
    runs; the step's row must read the same there. A wsl/linux step runs from a root-only copy in
    LOG_DIR/run (RUN_DIR=), deleted after. A windows step's files come from the Pi instead.

Config: /etc/pc-steps.conf (root only, written by the installer): REPO=<checkout> OWNER=<your user>
LOG_DIR=/var/log/pc-steps PC=<this PC's name, e.g. gaming or pad> KIND=wsl|linux.
PC_STEPS_CONF points elsewhere (tests).
"""
from __future__ import annotations

import base64
import fcntl
import hashlib
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pi_step_run as core  # noqa: E402  (installed next to this file)

PC_HOSTS = ("wsl", "windows", "linux")
KIND_HOSTS = {"wsl": ("wsl", "windows"), "linux": ("linux",)}    # what each install may run
SCRIPT_RE = {"wsl": re.compile(r"^[A-Za-z0-9_./-]+\.(sh|py)$"),
             "linux": re.compile(r"^[A-Za-z0-9_./-]+\.(sh|py)$"),
             "windows": re.compile(r"^[A-Za-z0-9_./-]+\.ps1$")}
UPDATE_TIMEOUT = 180
NEEDS_RE = re.compile(r"^#\s*pc-steps-needs:[ \t]*(.*)$", re.M)   # more repo files a Windows step needs
PATH_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*(/[A-Za-z0-9_][A-Za-z0-9_.-]*)*$")
MAX_FILES = 8
NEEDS_WINDOW = 16384          # the needs line is read from the script's head (its comment block)
MAX_BYTES = 512 * 1024


class Refused(core.Refused):
    pass


def load_conf() -> dict[str, str]:
    path = os.environ.get("PC_STEPS_CONF", "/etc/pc-steps.conf")
    conf = {}
    try:
        for line in Path(path).read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                conf[k.strip()] = v.strip()
    except OSError:
        raise Refused(f"no config {path}: run pc\\install-pc-steps.ps1 (Windows) or pc/install-pc-steps.sh") from None
    for k in ("REPO", "OWNER", "LOG_DIR", "PC"):
        if not conf.get(k):
            raise Refused(f"{k} missing in {path}")
    conf.setdefault("KIND", "wsl")
    if conf["KIND"] not in KIND_HOSTS or not core.PC_RE.match(conf["PC"]):
        raise Refused(f"bad KIND or PC in {path}")
    return conf


def pc_argv(host: str, command: str) -> tuple[str, list[str]]:
    """(script, args) of a wsl/windows step's command; Refused if it isn't a repo script with fixed flags."""
    try:
        words = shlex.split(command)
    except ValueError as e:
        raise Refused(f"bad command: {e}") from None
    if not words:
        raise Refused("empty command")
    script = words[0]
    if script.startswith("/") or ".." in script.split("/") or not SCRIPT_RE[host].match(script):
        want = ".ps1" if host == "windows" else ".sh or .py"
        raise Refused(f"command must be a repo script ({want})")
    for a in words[1:]:
        if not core.ARG_RE.match(a):
            raise Refused(f"argument not allowed: {a!r}")
    return script, words[1:]


def _ok(repo: Path, *args: str) -> bool:
    return core.git(repo, *args, check=False).returncode == 0


def _has(repo: Path, sha: str, head: str) -> bool:
    """sha is HEAD or an ancestor of it."""
    return _ok(repo, "merge-base", "--is-ancestor", sha, head)


def step_changed(repo: Path, a: str, b: str, st: dict, script: str) -> bool:
    """Did the step change between a and b: its row, its script, or any file its `when` names (the
    refresh step's script installs the runners, so those count too)?"""
    names = core.git(repo, "diff", "--name-only", a, b).stdout.split()
    when = re.compile(st["when"]) if st["when"] else None
    return any(f in (core.CATALOG, script) or (when and when.search(f)) for f in names)


def _object(repo: Path, oid: str, kind: str) -> bytes:
    """One git object, checked against its name: what the checkout's object store says can't be
    swapped for something else without the hash giving it away."""
    p = core.git(repo, "cat-file", kind, oid, check=False, binary=True)
    raw = p.stdout if p.returncode == 0 else b""
    if p.returncode != 0 or hashlib.sha1(f"{kind} {len(raw)}".encode() + b"\0" + raw).hexdigest() != oid:
        raise Refused(f"the PC's copy of {kind} {oid[:7]} doesn't match its hash (git fsck in WSL)")
    return raw


def _tree_entry(raw: bytes, name: bytes) -> tuple[bytes, str] | None:
    i = 0
    try:
        while i < len(raw):
            sp = raw.index(b" ", i)
            nul = raw.index(b"\0", sp)
            oid = raw[nul + 1:nul + 21]
            if len(oid) != 20:
                raise ValueError
            if raw[sp + 1:nul] == name:
                return raw[i:sp], oid.hex()
            i = nul + 21
    except ValueError:
        raise Refused("a tree in the PC's copy can't be read") from None
    return None


def verified_file(repo: Path, commit: str, path: str) -> bytes:
    """path's bytes at commit, every object on the way checked against its hash."""
    if not core.SHA_RE.match(commit) or not PATH_RE.match(path) or ".." in path.split("/"):
        raise Refused(f"bad path {path!r}")
    m = re.match(rb"tree ([0-9a-f]{40})\n", _object(repo, commit, "commit"))
    if not m:
        raise Refused(f"commit {commit[:7]} can't be read")
    oid = m.group(1).decode()
    parts = path.split("/")
    for i, name in enumerate(parts):
        entry = _tree_entry(_object(repo, oid, "tree"), name.encode())
        last = i == len(parts) - 1
        want = (b"100644", b"100755") if last else (b"40000",)    # a plain file, or a folder on the way
        if not entry or entry[0] not in want:
            raise Refused(f"{path} is not a file in the repo at {commit[:7]}")
        oid = entry[1]
    return _object(repo, oid, "blob")


def step_files(repo: Path, sha: str, st: dict, script: str) -> list[tuple[str, bytes]]:
    """The files a step runs from, read from the card's commit and checked: the script, then what its
    `# pc-steps-needs:` line names. The step's row must read the same at that commit."""
    try:
        rows = core.parse_catalog(verified_file(repo, sha, core.CATALOG).decode("utf-8"))
    except UnicodeDecodeError:
        raise Refused(f"{core.CATALOG} at {sha[:7]} can't be read") from None
    if rows.get(st["id"]) != st:
        raise Refused(f"{st['id']} at {sha[:7]} isn't the step that was checked: ask again from /steps")
    first = verified_file(repo, sha, script)
    m = NEEDS_RE.search(first[:NEEDS_WINDOW].decode("utf-8", "replace"))
    names = [script] + [n for n in (m.group(1).split() if m else []) if n != script]
    if len(names) > MAX_FILES or len(set(names)) != len(names):
        raise Refused(f"{script} names too many files")
    out, total = [(script, first)], len(first)
    for n in names[1:]:
        data = verified_file(repo, sha, n)
        total += len(data)
        out.append((n, data))
    if total > MAX_BYTES:
        raise Refused(f"{script} and its files are too big to send")
    return out


def bundle(repo: Path, sha: str, st: dict) -> bytes:
    """What the Pi's bot sends pc-step.ps1 on stdin for a Windows step, from the Pi's own copy of the
    repo at the card's commit (see Read-Bundle in pc/pc-step.ps1). Refused if it isn't a windows row."""
    if st["host"] != "windows":
        raise Refused(f"{st['id']} is not a Windows step")
    script, args = pc_argv("windows", st["command"])
    out = [f"STEP {st['id']} {st.get('pc') or 'any'}"]
    for name, data in step_files(repo, sha, st, script):
        out.append(f"FILE {name} {hashlib.sha256(data).hexdigest()} {base64.b64encode(data).decode()}")
    out += [f"WINDOWS {st['minutes']} {sha} {script} {' '.join(args)}".rstrip(), "END"]
    return ("\n".join(out) + "\n").encode()


def write_run_dir(conf: dict[str, str], sid: str, files: list[tuple[str, bytes]]) -> Path:
    """A fresh root-only folder holding the step's checked files, laid out as in the repo. Older
    run folders go first (one step runs at a time)."""
    base = Path(conf.get("RUN_DIR") or Path(conf["LOG_DIR"]) / "run")
    shutil.rmtree(base, ignore_errors=True)
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(base, 0o700)
    root = base / f"{time.strftime('%Y%m%d-%H%M%S')}-{sid}"
    root.mkdir(mode=0o700)
    for name, data in files:
        path = root / name
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o700)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
    return root


def update_checkout(conf: dict[str, str], say) -> None:
    """The PC's copy is behind: run pc/auto-update.sh once as the owner (fetch + fast-forward only)."""
    repo = Path(conf["REPO"])
    script = repo / "pc" / "auto-update.sh"
    if not script.is_file():
        return
    say("the PC's copy is behind main: updating it (pc/auto-update.sh)…")
    cmd = ["/usr/sbin/runuser", "-u", conf["OWNER"], "--", "/bin/bash", str(script)]
    try:
        subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=UPDATE_TIMEOUT,
                       env={"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8"})
    except (OSError, subprocess.TimeoutExpired):
        pass


def check_step(conf: dict[str, str], sid: str, sha: str, say=lambda s: None) -> tuple[dict, str, str, list[str]]:
    """Everything that must hold before a PC step runs. Returns (step, head, script, args)."""
    if not core.ID_RE.match(sid):
        raise Refused("bad step id")
    if not core.SHA_RE.match(sha):
        raise Refused("bad commit")
    repo = Path(conf["REPO"])
    if not _ok(repo, "cat-file", "-e", f"{sha}^{{commit}}") or not _has(repo, sha, "HEAD"):
        update_checkout(conf, say)
    if not _ok(repo, "cat-file", "-e", f"{sha}^{{commit}}") or not _has(repo, sha, "HEAD"):
        raise Refused(f"the PC's copy doesn't have {sha[:7]} yet (pc/auto-update.sh --status in WSL)")
    branch = core.git(repo, "symbolic-ref", "--quiet", "--short", "HEAD", check=False).stdout.strip()
    if branch != "main":
        raise Refused(f"the PC's copy is on {branch or 'a detached HEAD'}, not main")
    head = core.git(repo, "rev-parse", "HEAD").stdout.strip()
    if not _has(repo, head, "refs/remotes/origin/main"):
        raise Refused("the PC's copy has commits that aren't on GitHub's main")
    if core.tree_dirty(repo, conf["OWNER"]):
        raise Refused("tracked files have local edits on the PC: what would run isn't what was merged")
    steps = core.parse_catalog(core.git(repo, "show", f"{head}:{core.CATALOG}").stdout)
    st = steps.get(sid)
    if not st:
        raise Refused(f"{sid} is not in {core.CATALOG} at {head[:7]}")
    kind = conf.get("KIND", "wsl")
    if st["host"] not in KIND_HOSTS[kind]:
        where = "Omarchy" if kind == "linux" else "Windows or WSL"
        raise Refused(f"{sid} is not a step for {where} ({st['host']})")
    if st.get("pc") and st["pc"] != conf.get("PC"):
        raise Refused(f"{sid} is for {st['pc']}, and this PC is {conf.get('PC')}")
    script, args = pc_argv(st["host"], st["command"])
    if not _ok(repo, "cat-file", "-e", f"{head}:{script}"):
        raise Refused(f"{script} is not in the repo at {head[:7]}")
    if head != sha and step_changed(repo, sha, head, st, script):
        raise Refused(f"{sid} changed after {sha[:7]}: ask again from /steps to see it as it is now")
    return st, head, script, args


def run(argv: list[str], out, conf: dict[str, str] | None = None) -> int:
    def say(s: str) -> None:
        try:
            out.write(s.rstrip("\n") + "\n")
            out.flush()
        except (BrokenPipeError, OSError):
            pass

    try:
        conf = conf or load_conf()
        repo = Path(conf["REPO"])
        if argv == ["check"]:
            head = core.git(repo, "rev-parse", "HEAD").stdout.strip()
            say(f"OK ready {head[:7]} {conf.get('PC', '?')}")
            return 0
        if len(argv) != 3 or argv[0] != "run":
            raise Refused("expected: run <id> <commit>")
        st, head, script, args = check_step(conf, argv[1], argv[2], say)
    except core.Refused as e:
        say(f"ERR {e}")
        return 2

    if st["host"] == "windows":
        # never decided here: any Windows program can be root in WSL, so pc-step.ps1 takes a Windows
        # step only from the Pi (bundle(), sent on stdin)
        say(f"ERR {argv[1]} is a Windows step: the bot sends it to pc-step.ps1 itself (update the bot)")
        return 2
    try:
        files = step_files(repo, argv[2], st, script)
    except core.Refused as e:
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
    root = None
    try:
        root = write_run_dir(conf, st["id"], files)
        runner = "/bin/bash" if script.endswith(".sh") else "/usr/bin/python3"
        cmd = [runner, str(root / script), *args]
        return core._locked_run(st, cmd, argv[2], root, {**conf, "NO_DEPLOY_WAIT": "1"}, logdir, say)
    except OSError as e:
        say(f"ERR couldn't lay out the step's files: {e}")
        return 2
    finally:
        if root:
            shutil.rmtree(root, ignore_errors=True)
        lock.close()


def main() -> int:
    return run(sys.argv[1:], sys.stdout)


if __name__ == "__main__":
    sys.exit(main())
