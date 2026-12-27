"""Tests for scripts/install-inotify-limits.sh: when it restarts Jellyfin. On 2026-12-25 the step was run with
the limits already raised, restarted Jellyfin anyway and cut a Live TV recording in two. `docker` and `sysctl`
are stand-ins; the two paths the script writes and reads are pointed at a temporary folder."""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "install-inotify-limits.sh"

FAKE_DOCKER = """#!/usr/bin/env bash
echo "$*" >> "$FAKE_LOG"
case "$1" in
  inspect) case "$*" in *StartedAt*) echo "${FAKE_STARTED:-2026-12-01T00:00:00Z}" ;; *) echo "${FAKE_RUNNING:-true}" ;; esac ;;
  top) printf 'UID PID CMD\nabc 1 /usr/bin/jellyfin\n'; [ -z "${FAKE_FFMPEG:-}" ] || echo "abc 2 /usr/lib/jellyfin-ffmpeg/ffmpeg -i x /recordings/a.ts" ;;
  restart) exit "${FAKE_RESTART_RC:-0}" ;;
esac
"""
# the real sysctl makes the kernel's value follow the file; the stand-in does the same for the folder
FAKE_SYSCTL = """#!/usr/bin/env bash
conf="${@: -1}"
sed -n 's/^fs.inotify.max_user_watches=//p' "$conf" > "$INOTIFY_PROC/max_user_watches"
sed -n 's/^fs.inotify.max_user_instances=//p' "$conf" > "$INOTIFY_PROC/max_user_instances"
"""


class InotifyLimitsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        (self.tmp / "bin").mkdir()
        for name, text in (("docker", FAKE_DOCKER), ("sysctl", FAKE_SYSCTL)):
            f = self.tmp / "bin" / name
            f.write_text(text)
            f.chmod(f.stat().st_mode | stat.S_IXUSR)
        self.proc = self.tmp / "proc"
        self.proc.mkdir()
        self.log = self.tmp / "log"
        self.log.write_text("")

    def run_step(self, watches: int, **env) -> tuple[int, str]:
        (self.proc / "max_user_watches").write_text(f"{watches}\n")
        (self.proc / "max_user_instances").write_text("128\n")
        e = {**os.environ, "PATH": f"{self.tmp / 'bin'}:{os.environ['PATH']}", "FAKE_LOG": str(self.log),
             "INOTIFY_CONF": str(self.tmp / "90-media-inotify.conf"), "INOTIFY_PROC": str(self.proc), **env}
        p = subprocess.run(["bash", str(SCRIPT)], env=e, capture_output=True, text=True, timeout=30)
        return p.returncode, p.stdout + p.stderr

    def restarted(self) -> bool:
        return "restart jellyfin" in self.log.read_text()

    def test_low_limit_is_raised_and_jellyfin_restarted(self):
        rc, out = self.run_step(30599)
        self.assertEqual(rc, 0, out)
        self.assertTrue(self.restarted())
        self.assertEqual((self.proc / "max_user_watches").read_text().strip(), "524288")
        self.assertIn("Jellyfin restarted", out)

    LATER = "2099-01-01T00:00:00Z"     # Jellyfin started after the limits file was written

    def test_jellyfin_that_started_with_the_raised_limits_is_left_running(self):
        """2026-12-25: the limits were already raised, the step restarted Jellyfin anyway, mid-recording."""
        self.run_step(30599)
        self.log.write_text("")
        for ffmpeg in ("", "1"):
            with self.subTest(ffmpeg=ffmpeg):
                rc, out = self.run_step(524288, FAKE_STARTED=self.LATER, FAKE_FFMPEG=ffmpeg)
                self.assertEqual(rc, 0, out)
                self.assertFalse(self.restarted())
                self.assertIn("left running", out)

    def test_a_restart_put_off_is_done_by_the_next_run(self):
        rc, out = self.run_step(30599, FAKE_FFMPEG="1")
        self.assertEqual(rc, 1, out)
        self.assertFalse(self.restarted())
        conf = self.tmp / "90-media-inotify.conf"
        written = conf.stat().st_mtime_ns
        rc, out = self.run_step(524288, FAKE_FFMPEG="1")        # still recording: still waits
        self.assertEqual(rc, 1, out)
        self.assertFalse(self.restarted())
        rc, out = self.run_step(524288)                           # idle now: Jellyfin is older than the limits
        self.assertEqual(rc, 0, out)
        self.assertTrue(self.restarted())
        self.assertEqual(conf.stat().st_mtime_ns, written)        # an unchanged file keeps its time

    def test_ffmpeg_is_seen_in_a_long_process_list(self):
        """ffmpeg first, then a long list: a search that stops at its first match ends `docker top` early, and a
        piped search under pipefail then read as "no ffmpeg" and Jellyfin was restarted mid-recording."""
        docker = self.tmp / "bin" / "docker"
        docker.write_text(FAKE_DOCKER.replace("top) printf '", "top) echo 'abc 2 ffmpeg -i x'; yes filler | head -n 300000; printf '"))
        self.assertIn("yes filler", docker.read_text())
        rc, out = self.run_step(30599)
        self.assertEqual(rc, 1, out)
        self.assertFalse(self.restarted())

    def test_jellyfin_not_running_is_left_alone(self):
        rc, out = self.run_step(30599, FAKE_RUNNING="false")
        self.assertEqual(rc, 0, out)
        self.assertNotIn("top jellyfin", self.log.read_text())
        self.assertFalse(self.restarted())

    def test_the_card_says_when_it_restarts(self):
        row = next(ln for ln in (SCRIPT.parent / "steps" / "steps.tsv").read_text().splitlines()
                   if ln.startswith("pi-inotify-limits\t"))
        self.assertIn("not while it records or plays", row)


if __name__ == "__main__":
    unittest.main()
