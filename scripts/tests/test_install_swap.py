"""scripts/install-swap.sh: a bigger compressed swap for the Pi, from /steps.

The script runs here against a stand-in settings folder and a stand-in /proc/swaps; zramctl, mkswap and
swapon are stand-ins that log what they were asked to do."""
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "install-swap.sh"
STEPS = (ROOT / "scripts" / "steps" / "steps.tsv").read_text(encoding="utf-8")
SWAPS_2G = "Filename Type Size Used Priority\n/dev/zram0 partition 2097148 2097148 100\n"
SWAPS_4G = SWAPS_2G + "/dev/zram1 partition 2097148 0 100\n"


class InstallSwap(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.log = self.tmp / "log"
        self.log.write_text("")
        for name, body in (("zramctl", 'echo "zramctl $*" >> "$LOG"; echo /dev/zram9'),
                           ("mkswap", 'echo "mkswap $*" >> "$LOG"'),
                           ("swapon", 'echo "swapon $*" >> "$LOG"'),
                           ("swapoff", 'echo "swapoff $*" >> "$LOG"')):
            f = self.bin / name
            f.write_text(f"#!/usr/bin/env bash\n{body}\n")
            f.chmod(f.stat().st_mode | stat.S_IXUSR)
        self.swaps = self.tmp / "swaps"
        self.swaps.write_text(SWAPS_2G)

    def run_script(self, *args):
        env = {**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}", "LOG": str(self.log), "SWAP_TEST": "1",
               "SWAP_CONF_DIR": str(self.tmp / "conf.d"), "SWAP_PROC_SWAPS": str(self.swaps)}
        return subprocess.run(["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True)

    def test_writes_the_drop_in_and_adds_the_missing_half_now(self):
        p = self.run_script()
        self.assertEqual(p.returncode, 0, p.stderr)
        conf = (self.tmp / "conf.d" / "50-pi-stack.conf").read_text()
        self.assertIn("[Zram]\nFixedSizeMiB=4096\n", conf)
        log = self.log.read_text()
        self.assertIn("zramctl --find --size 2049M --algorithm zstd", log)
        self.assertIn("mkswap -q /dev/zram9", log)
        self.assertIn("swapon -p 100 /dev/zram9", log)

    def test_never_swaps_off(self):
        self.run_script()
        self.assertNotIn("swapoff", self.log.read_text())
        self.assertNotIn("swapoff", "\n".join(
            ln for ln in SCRIPT.read_text().splitlines() if not ln.lstrip().startswith("#")))

    def test_second_run_adds_nothing(self):
        self.swaps.write_text(SWAPS_4G)
        p = self.run_script()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.log.read_text(), "")
        self.assertIn("already", p.stdout)

    def test_status_changes_nothing(self):
        p = self.run_script("--status")
        self.assertEqual(p.returncode, 0)
        self.assertIn("swap now: 2047 MiB", p.stdout)
        self.assertFalse((self.tmp / "conf.d").exists())
        self.assertEqual(self.log.read_text(), "")

    def test_remove_takes_the_drop_in_away(self):
        self.run_script()
        p = self.run_script("--remove")
        self.assertEqual(p.returncode, 0)
        self.assertFalse((self.tmp / "conf.d" / "50-pi-stack.conf").exists())

    def test_needs_root_outside_tests(self):
        text = SCRIPT.read_text()
        self.assertIn("$EUID -eq 0", text)

    def test_the_bot_offers_it_as_a_step(self):
        row = [ln for ln in STEPS.splitlines() if ln.startswith("pi-swap\t")]
        self.assertEqual(len(row), 1)
        cols = row[0].split("\t")
        self.assertEqual(cols[1], "pi")
        self.assertEqual(cols[4], "scripts/install-swap.sh")


if __name__ == "__main__":
    unittest.main()
