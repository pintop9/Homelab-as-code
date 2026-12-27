"""
statefile.py — write a small JSON state file only when its content changed
===========================================================================
The bot's background jobs run every 20 s to 5 min and keep their memory in JSON
files next to the bot. Most rounds change nothing, and rewriting the same bytes
each time only costs CPU and SD-card wear. write_json() compares the new text
with the file (read back from the page cache: no SD write) and writes only when
they differ, as before: a temp file swapped in with os.replace, so a power cut
leaves the old file whole.
"""
from __future__ import annotations

import json
import os


def _without(d: dict, keys) -> str:
    return json.dumps({k: v for k, v in d.items() if k not in keys})


def write_json(path: str, data, *, indent: int | None = None, ensure_ascii: bool = True,
               fsync: bool = False, ignore: tuple = ()) -> bool:
    """Save `data` as JSON (json.dump's format with these options) unless the file already
    holds exactly that. `ignore`: top-level keys (of a dict) whose change alone doesn't need
    a write. Returns True when it wrote. Raises like open/json.dumps (callers keep their
    own try/except); bad data fails before anything on disk is touched."""
    text = json.dumps(data, indent=indent, ensure_ascii=ensure_ascii)
    try:
        with open(path, encoding="utf-8") as fh:
            old = fh.read()
    except (OSError, ValueError):       # missing, unreadable or not text: write it
        old = None
    if old == text:
        return False
    if old is not None and ignore and isinstance(data, dict):
        try:
            prev = json.loads(old)
        except ValueError:
            prev = None
        if isinstance(prev, dict) and _without(prev, ignore) == _without(data, ignore):
            return False
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
        if fsync:
            fh.flush()
            os.fsync(fh.fileno())
    os.replace(tmp, path)               # whole file or the old one, never half
    return True
