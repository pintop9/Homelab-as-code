"""Hermes's minute health watch reads the kernel's files, not programs (vcgencmd, df)."""
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

import hermes


def _no_programs(*a, **k):
    raise AssertionError(f"started a program: {a!r}")


class HealthReads(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        for name, value in (("_throttled_file", None), ("_throttled_looked", False), ("_has_vcgencmd", None)):
            p = mock.patch.object(hermes, name, value)
            p.start()
            self.addCleanup(p.stop)
        hermes._statvfs_busy.clear()

    def _file(self, name, text):
        p = os.path.join(self.dir, name)
        with open(p, "w") as f:
            f.write(text)
        return p

    def test_temperature_from_the_kernel_file(self):
        with mock.patch.object(hermes, "_SYS_TEMP", self._file("temp", "48312\n")), \
             mock.patch.object(hermes, "_sh", _no_programs):
            self.assertAlmostEqual(hermes._temp_c(), 48.312)

    def test_temperature_falls_back_to_vcgencmd(self):
        with mock.patch.object(hermes, "_SYS_TEMP", os.path.join(self.dir, "missing")), \
             mock.patch.object(hermes.shutil, "which", return_value="/usr/bin/vcgencmd"), \
             mock.patch.object(hermes, "_sh", return_value="temp=51.0'C"):
            self.assertEqual(hermes._temp_c(), 51.0)

    def test_no_vcgencmd_is_never_started(self):
        with mock.patch.object(hermes, "_SYS_TEMP", os.path.join(self.dir, "missing")), \
             mock.patch.object(hermes, "_THROTTLED_GLOBS", (os.path.join(self.dir, "none*"),)), \
             mock.patch.object(hermes.shutil, "which", return_value=None) as which, \
             mock.patch.object(hermes, "_sh", _no_programs):
            for _ in range(3):
                self.assertIsNone(hermes._temp_c())
                self.assertEqual(hermes._throttled_now(), 0)
            self.assertEqual(which.call_count, 1)

    def test_throttled_bits_from_the_firmware_file(self):
        path = self._file("get_throttled", "50005\n")       # under-voltage + throttled now, and since boot
        with mock.patch.object(hermes, "_THROTTLED_GLOBS", (path,)), \
             mock.patch.object(hermes, "_sh", _no_programs):
            self.assertEqual(hermes._throttled_now(), 0x5)
        self._file("get_throttled", "50000\n")             # only "since boot": nothing right now
        with mock.patch.object(hermes, "_sh", _no_programs):
            self.assertEqual(hermes._throttled_now(), 0)

    def test_disk_percent_matches_df(self):
        if not shutil.which("df"):
            self.skipTest("no df here")
        out = subprocess.run(["df", "-P", self.dir], capture_output=True, text=True).stdout.splitlines()[-1]
        expected = float(out.split()[4].rstrip("%"))
        with mock.patch.object(hermes, "_sh", _no_programs), mock.patch.object(hermes, "_msh", _no_programs):
            got = hermes._disk_pct(self.dir)
        self.assertLessEqual(abs(got - expected), 1)        # the disk may change between the two reads

    def test_a_drive_that_doesnt_answer(self):
        release = threading.Event()
        calls = []

        def stuck(path):
            calls.append(path)
            release.wait(5)
            raise OSError("gone")

        with mock.patch.object(hermes.os, "statvfs", stuck):
            t0 = time.monotonic()
            self.assertIsNone(hermes._local_disk_pct("/storage/shows", timeout=0.2))
            self.assertLess(time.monotonic() - t0, 2)
            self.assertIsNone(hermes._local_disk_pct("/storage/shows", timeout=0.2))   # still stuck: not read again
            self.assertEqual(calls, ["/storage/shows"])
            release.set()
            for _ in range(100):
                if "/storage/shows" not in hermes._statvfs_busy:
                    break
                time.sleep(0.01)
            self.assertNotIn("/storage/shows", hermes._statvfs_busy)

    def test_media_pc_drives_still_use_df_there(self):
        with mock.patch("media_host.remote", return_value=True), \
             mock.patch.object(hermes, "_msh", return_value="/dev/sdb1 100 50 50 51% /storage/shows") as msh:
            self.assertEqual(hermes._disk_pct("/storage/shows"), 51.0)
            msh.assert_called_once()


if __name__ == "__main__":
    unittest.main()
