#!/usr/bin/env python3
"""Does this PR need the full scripts check (pi-checks.yml, job "scripts")?

    scripts_check_scope.py < changed-files    -> prints "full" or "light"

The full check (~7 min on the Pi) tests the deploy, CI, Pi-hole, PC and Hermes scripts. A PR that
only changes files it never reads gets the light check instead: the repo-wide old-script-path test (test_pi_units.NoOptScriptsTest),
which takes under a second. "light" only when every changed file is one of:
  docs/...  and *.md files, except README.md and pi/README.md (that test reads them)
  scripts/gsbot/...  the bot, except its .sh files (bash syntax checks them); the bot has its own
                     tests (bot-pi-test.yml, bot-check.yml)
  whatsapp-bot/...   except install.sh (bash syntax checks it)
  picc/...           has its own tests (picc-check.yml)
Anything else, an empty list, or a file this can't classify means "full".
"""
import re
import sys

LIGHT = re.compile(r"^(docs/|scripts/gsbot/|whatsapp-bot/|picc/)|\.md$")
ALWAYS_FULL = re.compile(r"^(README\.md|pi/README\.md)$|^(scripts/gsbot|whatsapp-bot)/.*\.sh$")


def scope(files: list[str]) -> str:
    files = [f.strip() for f in files if f.strip()]
    if not files:
        return "full"
    for f in files:
        if ALWAYS_FULL.search(f) or not LIGHT.search(f):
            return "full"
    return "light"


if __name__ == "__main__":
    print(scope(sys.stdin.read().splitlines()))
