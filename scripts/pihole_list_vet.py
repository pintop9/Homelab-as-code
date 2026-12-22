#!/usr/bin/env python3
"""pihole_list_vet.py: check blocklists BEFORE they reach the Pi. Needs no Pi-hole and changes nothing.

scripts/pihole-adlists.sh adds every list in config/pihole/adlists.txt to the live Pi-hole on deploy,
and the weekly scripts/pihole_list_health.py only finds a problem after it is live. This catches the
two ways a new list hurts, on the PR:
  - a list that would block a domain in config/pihole/never-block.txt (the tunnel, DNS, deploys,
    the bot), named with the list line that does it
  - an address that doesn't download, or downloads a web page or an almost empty file instead of a
    list (a typo, a moved repo), which would leave Pi-hole with a broken list

Usage:
    python3 scripts/pihole_list_vet.py               every https:// list in config/pihole/adlists.txt
    python3 scripts/pihole_list_vet.py URL [URL ...] only these, e.g. a list you are about to add
    python3 scripts/pihole_list_vet.py --json        for tools

A list line blocks a never-block domain the way Pi-hole's gravity would: the domain itself (hosts or
plain-domain lines), or an adblock entry ||domain^ for it or a parent domain. Adblock exceptions (@@)
block nothing. Your allowlist on the Pi isn't known here, so a hit fails even if you allowlisted it:
pick another list, or take the domain out of never-block.txt if it really may be blocked.
file:// lists live on the Pi only and are skipped.

Exit: 0 all fine, 1 a list blocks a never-block domain or doesn't download as a list, 2 couldn't run.

Env: PIHOLE_ADLISTS_FILE (config/pihole/adlists.txt), PIHOLE_NEVER_BLOCK_FILE (config/pihole/never-block.txt),
     PIHOLE_LIST_MIN_DOMAINS (100: fewer means it isn't a real list), PIHOLE_LIST_MAX_MB (64)
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from pihole_check import repo_lists  # noqa: E402  (adlists.txt, read as pihole-adlists.sh reads it)
from pihole_list_health import candidates, read_never_block  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
UA = "pi-blocklist-vet/1"
HOSTS_IP = re.compile(r"^(0\.0\.0\.0|127\.0\.0\.1|::1?|0:0:0:0:0:0:0:[01])$")
ADBLOCK = re.compile(r"^\|\|([^\^/|$]+)\^(\$.*)?$")


@dataclass
class Vetted:
    address: str
    note: str = ""
    domains: int = 0
    error: str = ""
    hits: list[str] = field(default_factory=list)   # "never-block domain: list line"

    @property
    def ok(self) -> bool:
        return not self.error and not self.hits


def parse_list(text: str) -> set[str]:
    """The entries gravity would store: 'example.com' (hosts / plain lines) or '||example.com^' (adblock)."""
    out: set[str] = set()
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip() if not raw.lstrip().startswith("||") else raw.strip()
        if not line or line[0] in "!#[" or line.startswith("@@"):
            continue
        m = ADBLOCK.match(line)
        if m:
            out.add("||" + m.group(1).lower().rstrip(".") + "^")
            continue
        parts = line.split()
        if len(parts) >= 2 and HOSTS_IP.match(parts[0]):
            out.update(p.lower().rstrip(".") for p in parts[1:] if "." in p)
        elif len(parts) == 1 and "." in parts[0] and "/" not in parts[0]:
            out.add(parts[0].lower().rstrip("."))
    out.discard("localhost")
    return out


def download(url: str, max_bytes: int, timeout: int = 60, tries: int = 2) -> str:
    last = ""
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = r.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise ValueError(f"bigger than {max_bytes:,} bytes (PIHOLE_LIST_MAX_MB)")
            return data.decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            last = f"HTTP {e.code}"
            if e.code < 500:
                break
        except (urllib.error.URLError, OSError, ValueError) as e:
            last = str(getattr(e, "reason", e))
        if i + 1 < tries:
            time.sleep(3)
    raise RuntimeError(last or "download failed")


def vet(address: str, note: str, never: list[tuple[str, str]], fetch, min_domains: int) -> Vetted:
    v = Vetted(address, note)
    try:
        text = fetch(address)
    except RuntimeError as e:
        v.error = f"doesn't download ({e})"
        return v
    if re.search(r"<\s*(html|!doctype)", text[:2048], re.I):
        v.error = "downloads a web page, not a list (wrong address? use the raw file's address)"
        return v
    entries = parse_list(text)
    v.domains = len(entries)
    if v.domains < min_domains:
        v.error = f"only {v.domains} domains (fewer than {min_domains}): not a real list?"
    for d, _ in never:
        for c in candidates(d):
            if c in entries:
                v.hits.append(d if c == d else f"{d} (by {c})")
                break
    return v


def render(results: list[Vetted], skipped: list[str], n_never: int) -> str:
    out = [f"Blocklist check against {n_never} never-block domains (config/pihole/never-block.txt)"]
    for v in results:
        name = f"{v.note} ({v.address})" if v.note else v.address
        if v.ok:
            out.append(f"✅ {name}: {v.domains} domains, blocks none of them")
            continue
        out.append(f"❌ {name}" + (f": {v.domains} domains" if v.domains else ""))
        if v.error:
            out.append(f"   {v.error}")
        for h in v.hits:
            out.append(f"   would block {h}")
    for s in skipped:
        out.append(f"⏭ {s}: on the Pi only (file://), not checked here")
    bad = [v for v in results if not v.ok]
    if any(v.hits for v in bad):
        out.append("Fix: pick another list, or take the domain out of never-block.txt if it may really be "
                   "blocked. Allowlisting it on the Pi works too, but this check can't see that.")
    out.append(f"{len(results) - len(bad)} of {len(results)} lists fine" if results else "no lists to check")
    return "\n".join(out)


def main(argv: list[str] | None = None, fetch=None) -> int:
    p = argparse.ArgumentParser(description="Check blocklists before they reach the Pi (read-only, no Pi-hole).")
    p.add_argument("urls", nargs="*", help="lists to check instead of config/pihole/adlists.txt")
    p.add_argument("--json", action="store_true", help="print JSON instead of the report")
    args = p.parse_args(argv)
    lists_file = Path(os.environ.get("PIHOLE_ADLISTS_FILE") or ROOT / "config" / "pihole" / "adlists.txt")
    never_file = Path(os.environ.get("PIHOLE_NEVER_BLOCK_FILE") or ROOT / "config" / "pihole" / "never-block.txt")
    try:
        min_domains = int(os.environ.get("PIHOLE_LIST_MIN_DOMAINS") or 100)
        max_bytes = int(os.environ.get("PIHOLE_LIST_MAX_MB") or 64) * 2**20
        never = read_never_block(never_file)
        lists = [(u, "") for u in args.urls] if args.urls else repo_lists(lists_file)
    except (OSError, ValueError) as e:
        print(f"Blocklist check couldn't run: {e}", file=sys.stderr)
        return 2
    if fetch is None:
        def fetch(u: str) -> str:
            return download(u, max_bytes)
    results, skipped = [], []
    for url, note in lists:
        if url.startswith("https://"):
            results.append(vet(url, note, never, fetch, min_domains))
        elif url.startswith("file://"):
            skipped.append(url)
        else:
            results.append(Vetted(url, note, error="not an https:// address (pihole-adlists.sh would refuse it)"))
    if args.json:
        print(json.dumps({"lists": [asdict(v) | {"ok": v.ok} for v in results], "skipped": skipped,
                          "never_block": len(never)}, indent=2))
    else:
        print(render(results, skipped, len(never)))
    return 0 if all(v.ok for v in results) else 1


if __name__ == "__main__":
    sys.exit(main())
