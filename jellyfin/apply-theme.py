#!/usr/bin/env python3
"""jellyfin/apply-theme.py: give Jellyfin the look in jellyfin/theme.css.

    python3 jellyfin/apply-theme.py            put theme.css in Jellyfin's Custom CSS
    python3 jellyfin/apply-theme.py --check    say whether Jellyfin has the current theme.css (changes nothing)
    python3 jellyfin/apply-theme.py --undo     put back the Custom CSS from before the theme

Run it on the machine with Jellyfin, as your normal user. Safe to run again. Only the Custom CSS changes:
the login message and splash screen stay as they are. The CSS it replaces is saved first in
~/.local/state/jellyfin-theme/before.css (JELLYFIN_THEME_BACKUP changes the file).

It uses JELLYFIN_API_KEY (and JELLYFIN_URL) from the environment, scripts/gsbot/.env or .env, and asks
for the key when none has one. The key is never printed.
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
THEME = REPO / "jellyfin" / "theme.css"
ENV_FILES = (REPO / "scripts" / "gsbot" / ".env", REPO / ".env")
BACKUP = Path.home() / ".local" / "state" / "jellyfin-theme" / "before.css"
BRANDING = "/System/Configuration/branding"
MARK = "/* Our own look for Jellyfin's web client"   # how theme.css starts: tells our CSS from the owner's


def setting(name: str, default: str = "") -> str:
    """The environment first, then the bot's .env, then the repo's .env (as livetv/setup.py)."""
    if os.environ.get(name):
        return os.environ[name]
    for path in ENV_FILES:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        found = re.findall(rf"^{name}=(.*)$", text, re.M)
        value = found[-1].strip().strip("\"'") if found else ""
        if value:
            return value
    return default


class Jellyfin:
    def __init__(self, url: str, key: str):
        self.url, self.key = url.rstrip("/"), key

    def call(self, path: str, body=None):
        req = urllib.request.Request(
            self.url + path, method="GET" if body is None else "POST",
            data=None if body is None else json.dumps(body).encode(),
            headers={"Authorization": f'MediaBrowser Token="{self.key}"', "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read()
        return json.loads(raw) if raw.strip() else None

    def branding(self) -> dict:
        conf = self.call(BRANDING)
        if not isinstance(conf, dict):
            raise ValueError("no branding settings in the answer")
        return conf

    def set_css(self, conf: dict, css: str) -> None:
        """Send every branding field back as it was, with only the CSS changed, and read it back."""
        self.call(BRANDING, {**conf, "CustomCss": css})
        if (self.branding().get("CustomCss") or "") != css:
            raise ValueError("Jellyfin didn't keep the new CSS")


def run(jf: Jellyfin, theme: str, backup: Path, mode: str) -> int:
    conf = jf.branding()   # a wrong key or a stopped Jellyfin fails here, before anything is written
    live = conf.get("CustomCss") or ""
    if mode == "check":
        print("✔ Jellyfin has the current theme." if live == theme else
              "✘ Jellyfin has an older version of the theme. Run this without --check." if live.startswith(MARK) else
              "✘ The theme isn't on. Run this without --check.")
        return 0 if live == theme else 1
    if mode == "undo":
        if not live.startswith(MARK):
            print("✔ Nothing to undo: Jellyfin isn't using this theme.")
            return 0
        if not backup.is_file():
            print(f"✘ No saved CSS in {backup}. To go back to Jellyfin's own look, empty "
                  "Dashboard → Branding → Custom CSS.", file=sys.stderr)
            return 1
        jf.set_css(conf, backup.read_bytes().decode("utf-8"))
        print("✔ The earlier CSS is back. Reload Jellyfin to see it.")
        return 0
    if live == theme:
        print("✔ Already on, nothing to change.")
        return 0
    if not live.startswith(MARK):   # a newer version of the theme must not replace the owner's own CSS in the backup
        backup.parent.mkdir(parents=True, exist_ok=True)
        backup.write_bytes(live.encode("utf-8"))
        print(f"✔ Saved the earlier CSS to {backup}")
    jf.set_css(conf, theme)
    print("✔ The theme is on. Reload Jellyfin, or close the app and open it again, to see it.")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Our own look for Jellyfin's web client.")
    group = ap.add_mutually_exclusive_group()
    group.add_argument("--check", dest="mode", action="store_const", const="check", help="only say whether it is on")
    group.add_argument("--undo", dest="mode", action="store_const", const="undo", help="put the earlier CSS back")
    args = ap.parse_args(argv)

    key = setting("JELLYFIN_API_KEY")
    if not key:
        print("Jellyfin API key: Jellyfin → Dashboard → API Keys → + (name it theme)")
        key = getpass.getpass("  Jellyfin API key (hidden): ").strip()
    if not key:
        print("✘ no Jellyfin API key", file=sys.stderr)
        return 1
    url = setting("JELLYFIN_URL", "http://127.0.0.1:8096")
    backup = Path(setting("JELLYFIN_THEME_BACKUP", str(BACKUP))).expanduser()
    try:
        # bytes, so line endings reach Jellyfin exactly as they are in the file
        return run(Jellyfin(url, key), THEME.read_bytes().decode("utf-8"), backup, args.mode or "apply")
    except urllib.error.HTTPError as e:
        why = ("it refused the API key. Check JELLYFIN_API_KEY" if e.code == 401 else
               "this API key may not change settings" if e.code == 403 else f"HTTP {e.code}")
        print(f"✘ Jellyfin: {why}.", file=sys.stderr)
    except urllib.error.URLError as e:
        print(f"✘ Jellyfin doesn't answer at {url}: {e.reason}", file=sys.stderr)
    except (OSError, ValueError) as e:
        print(f"✘ {e}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
