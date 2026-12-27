""".env.example: a fresh install copies it to .env as it is, so every module must load with its values.

Empty lines like `JACKETT_TIMEOUT=` reach os.environ as "", and `int("")` at import stopped the bot from
starting at all."""
import os
import re
import subprocess
import sys
import tempfile
import unittest

BOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Each module in a fresh interpreter, with only the .env.example values set.
_PROBE = r"""
import importlib, os, re, sys
bot = sys.argv[1]
for line in open(os.path.join(bot, ".env.example"), encoding="utf-8"):
    m = re.match(r"^([A-Z_0-9]+)=(.*)$", line.strip())
    if m:
        os.environ[m.group(1)] = m.group(2)
sys.path.insert(0, bot)
bad = []
for name in sys.argv[2:]:
    try:
        importlib.import_module(name)
    except SystemExit:
        pass
    except Exception as e:  # noqa: BLE001
        bad.append(f"{name}: {type(e).__name__}: {e}")
print("\n".join(bad))
"""

# Modules that do work at import (start the bot, print a diagnosis) are left out.
_SKIP = {"gsbot2", "demo", "tgsim", "diag"}


class EnvExampleLoads(unittest.TestCase):
    def test_every_module_loads_with_the_example_values(self):
        mods = sorted(f[:-3] for f in os.listdir(BOT) if f.endswith(".py") and f[:-3] not in _SKIP)
        with tempfile.TemporaryDirectory() as tmp:
            out = subprocess.run([sys.executable, "-c", _PROBE, BOT, *mods], cwd=tmp,
                                 capture_output=True, text=True, timeout=240)
        self.assertEqual(out.returncode, 0, out.stderr[-2000:])
        self.assertEqual(out.stdout.strip(), "", "modules that fail with .env.example's values:\n" + out.stdout)

    def test_empty_numbers_fall_back_to_their_defaults(self):
        env = dict(os.environ, JACKETT_TIMEOUT="", WATCH_EARLY_HOURS="")
        code = ("import sys; sys.path.insert(0, sys.argv[1]); import torrent2, watchlist; "
                "print(torrent2.SEARCH_TIMEOUT, watchlist.EARLY_HOURS)")
        with tempfile.TemporaryDirectory() as tmp:
            out = subprocess.run([sys.executable, "-c", code, BOT], cwd=tmp, env=env,
                                 capture_output=True, text=True, timeout=120)
        self.assertEqual(out.returncode, 0, out.stderr[-2000:])
        self.assertEqual(out.stdout.split()[-2:], ["50", "24.0"])


if __name__ == "__main__":
    unittest.main()
