"""handheld_saves.py: where the handheld's game saves land on the Pi (used by scripts/pc_remote.py).

The handheld (muOS, handheld/save-backup.sh) uploads each RetroArch save file and save state it
has, one request per file, whenever it joins Wi-Fi. This module checks the path it sends and stores
the file under the backup folder:

  <PC_REMOTE_SAVES_DIR>/<device>/file/<core>/<game>.srm        latest save file
  <PC_REMOTE_SAVES_DIR>/<device>/state/<core>/<game>.state     latest save state
  <PC_REMOTE_SAVES_DIR>/<device>/.versions/<same path>.<UTC time>   every copy that got replaced

Nothing is ever deleted: a file that comes in with new content moves the old copy to .versions/.
An upload with the same content as the stored copy changes nothing.

The backup folder itself is never created here (the installer makes it), so a drive that isn't
mounted gives an error instead of filling the SD card.
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import unquote

KINDS = ("file", "state")          # muOS: /run/muos/storage/save/file and .../save/state
MAX_PARTS = 8
MAX_PART_BYTES = 200
MAX_PATH_CHARS = 1024
DEVICE_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
CHUNK = 1 << 16
_LOCK = threading.Lock()


class SaveError(Exception):
    """A request the Pi refuses; .code is the HTTP status to answer with."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


def saves_dir() -> Path | None:
    raw = os.environ.get("PC_REMOTE_SAVES_DIR", "").strip()
    return Path(os.path.expanduser(raw)) if raw else None


def max_bytes() -> int:
    return int(os.environ.get("PC_REMOTE_SAVES_MAX_MB") or 64) << 20


def min_free_bytes() -> int:
    return int(os.environ.get("PC_REMOTE_SAVES_MIN_FREE_MB") or 1024) << 20


def check_device(raw: str | None) -> str:
    device = (raw or "rg40xxh").strip().lower()
    if not DEVICE_RE.match(device):
        raise SaveError(400, "X-Device: use a-z, 0-9 and '-', up to 32 characters")
    return device


def check_path(raw: str | None) -> tuple[str, ...]:
    """The percent-encoded X-Save-Path -> its parts, e.g. ('file', 'Snes9x', 'Game (USA).srm').

    Only names under file/ or state/, no '.', '..' or hidden names, no control characters, so a
    path can never leave the device's folder or land in .versions/."""
    if not raw:
        raise SaveError(400, "missing X-Save-Path")
    try:
        path = unquote(raw, errors="strict")
    except UnicodeDecodeError:
        raise SaveError(400, "X-Save-Path isn't UTF-8") from None
    if len(path) > MAX_PATH_CHARS or "\\" in path:
        raise SaveError(400, "bad X-Save-Path")
    parts = tuple(path.split("/"))
    if not 2 <= len(parts) <= MAX_PARTS or parts[0] not in KINDS:
        raise SaveError(400, f"X-Save-Path must start with {' or '.join(KINDS)}/ and name a file")
    for part in parts:
        if (not part or part.startswith(".") or len(part.encode()) > MAX_PART_BYTES
                or any(ord(c) < 32 or ord(c) == 127 for c in part)):
            raise SaveError(400, "bad X-Save-Path")
    return parts


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(CHUNK), b""):
            h.update(block)
    return h.hexdigest()


def _inside(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def store(root: Path | None, device: str, parts: tuple[str, ...], body, length: int,
          now: float | None = None) -> str:
    """Read `length` bytes from `body` into root/device/<parts>. Returns 'new', 'updated' or 'same'."""
    if root is None:
        raise SaveError(503, "save backups aren't set up on the Pi (sudo bash scripts/install-pc-remote.sh)")
    if not root.is_dir():
        raise SaveError(503, f"backup folder {root} is missing (is its drive mounted?)")
    if length < 0 or length > max_bytes():
        raise SaveError(413, f"a save over {max_bytes() >> 20} MB")
    if shutil.disk_usage(root).free - length < min_free_bytes():
        raise SaveError(507, "the backup drive is nearly full")
    base = root / device
    dest = base.joinpath(*parts)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if not _inside(dest.parent, root) or dest.is_symlink() or (dest.exists() and not dest.is_file()):
        raise SaveError(400, "bad X-Save-Path")

    fd, tmp_name = tempfile.mkstemp(prefix=".upload-", dir=dest.parent)
    tmp = Path(tmp_name)
    try:
        h = hashlib.sha256()
        left = length
        with os.fdopen(fd, "wb") as out:
            while left:
                block = body.read(min(CHUNK, left))
                if not block:
                    raise SaveError(400, "upload ended early")
                h.update(block)
                out.write(block)
                left -= len(block)
            out.flush()
            os.fsync(out.fileno())
        with _LOCK:
            if dest.exists():
                if _sha256(dest) == h.hexdigest():
                    return "same"
                stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime(now if now is not None else time.time()))
                old = base.joinpath(".versions", *parts[:-1], f"{parts[-1]}.{stamp}")
                old.parent.mkdir(parents=True, exist_ok=True)
                n = 1
                while old.exists():      # two changes in one second: keep both
                    old = old.with_name(f"{parts[-1]}.{stamp}-{n}")
                    n += 1
                os.replace(dest, old)
                os.replace(tmp, dest)
                return "updated"
            os.replace(tmp, dest)
            return "new"
    finally:
        tmp.unlink(missing_ok=True)


def summary(device: str, counts: dict) -> str:
    """The Telegram line for one sync: '🎮 Handheld saves (rg40xxh): 2 new, 1 updated, 40 already backed up'."""
    words = [("new", "new"), ("updated", "updated"), ("same", "already backed up"), ("failed", "failed")]
    bits = [f"{int(counts[k])} {label}" for k, label in words if int(counts.get(k) or 0)]
    mark = " ❌" if int(counts.get("failed") or 0) else ""
    return f"💾 Handheld saves ({device}): {', '.join(bits) or 'nothing new'}{mark}"


def check_done(body: dict) -> dict:
    """POST /api/saves/done: {"new": n, "updated": n, "same": n, "failed": n}, small whole numbers only."""
    out = {}
    for k in ("new", "updated", "same", "failed"):
        v = body.get(k, 0)
        if not isinstance(v, int) or isinstance(v, bool) or not 0 <= v <= 100000:
            raise ValueError(f"{k} must be a whole number")
        out[k] = v
    return out
