"""Tests for scripts/sd_cleanup.py: which logs are archived, how, and what the run reports (temp folders only)."""
import gzip
import importlib.util
import io
import os
import shutil
import stat
import subprocess
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("sd_cleanup", os.path.join(HERE, "..", "sd_cleanup.py"))
sd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sd)

DAY = 86400
NOW = time.time()


def make(path: Path, days_old: float, text: str = "line\n" * 200) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    t = NOW - days_old * DAY
    os.utime(path, (t, t))
    return path


class RotatedNames(unittest.TestCase):
    def test_rotated_logs(self):
        for name in ("syslog.1", "auth.log.2.gz", "wtmp.1", "dpkg.log.1", "Plex Media Server.1.log",
                     "sonarr.0.txt", "log.1.txt", "log_20261201.log", "bazarr.log.2026-12-01",
                     "syslog-20261201.gz", "qbittorrent.log.bak", "qbittorrent.log.bak1",
                     "weekly-maintenance-20261201.log.gz"):
            self.assertTrue(sd.is_rotated_log(name), name)

    def test_live_logs_and_other_files(self):
        for name in ("syslog", "sonarr.txt", "qbittorrent.log", "updates.log", "lastlog", "history.jsonl",
                     "logs.db.1", "known-good.json", "config.xml.1", "perf-2026-12-18-1200-before.txt",
                     "movie.mkv", "notes.txt"):
            self.assertFalse(sd.is_rotated_log(name), name)


class Select(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.logs = self.tmp / "logs"
        self.archive = self.logs / "archive"          # inside a source, like /opt/logs/archive

    def rel(self, items):
        return sorted(str(p.relative_to(self.logs)) for p, _ in items)

    def test_only_old_rotated_logs_and_never_the_newest_of_a_folder(self):
        make(self.logs / "syslog", 30)                         # live: no rotation suffix
        make(self.logs / "syslog.1", 8)
        make(self.logs / "syslog.2.gz", 15)
        make(self.logs / "dpkg.log.1", 0.5)                    # newest of logs/, and under a day old
        make(self.logs / "app.db.1", 30)                       # a database copy, not a log
        make(self.logs / "known-good.json", 30)
        make(self.logs / "apt" / "history.log.1.gz", 10)       # newest of apt/
        make(self.logs / "apt" / "history.log.2.gz", 12)
        make(self.logs / "young" / "x.log.1", 3)               # younger than 7 days
        make(self.logs / "young" / "x.log.2", 2)
        make(self.logs / "journal" / "old.log.1", 30)          # never entered
        make(self.logs / "journal" / "old.log.2", 31)
        make(self.logs / "pihole" / "pihole.log.1", 30)
        make(self.logs / "pihole" / "pihole.log.2", 31)
        make(self.archive / "2026-01" / "a.log.1.20260101-000000.gz", 300)
        make(self.archive / "2026-01" / "b.log.1.20260101-000000.gz", 301)
        target = make(self.tmp / "elsewhere" / "z.log.1", 30)
        os.symlink(target, self.logs / "link.log.3")           # a link: never followed or moved
        picked, skipped = sd.select([self.logs], self.archive, 7, NOW)
        self.assertEqual(self.rel(picked), ["apt/history.log.2.gz", "syslog.1", "syslog.2.gz"])
        self.assertEqual([(str(p.relative_to(self.logs)), why) for p, why in skipped],
                         [("apt/history.log.1.gz", "newest log in its folder")])

    def test_a_file_a_program_has_open_stays(self):
        make(self.logs / "a.log.1", 1.5)
        busy = make(self.logs / "a.log.2", 20)
        make(self.logs / "a.log.3", 21)
        st = os.stat(busy)
        picked, skipped = sd.select([self.logs], self.archive, 1, NOW, in_use={(st.st_dev, st.st_ino)})
        self.assertEqual(self.rel(picked), ["a.log.3"])
        self.assertIn((busy, "a program still has it open"), skipped)

    def test_a_folder_on_another_drive_than_the_archive_is_skipped(self):
        make(self.logs / "a.log.1", 20)
        make(self.logs / "a.log.2", 21)
        with mock.patch.object(sd, "device_of", return_value=-7):
            picked, skipped = sd.select([self.logs], self.archive, 7, NOW)
        self.assertEqual(picked, [])
        self.assertEqual(skipped, [(self.logs, "on another drive than the archive")])

    def test_root_media_and_missing_folders(self):
        picked, skipped = sd.select(["/", "/storage/shows", str(self.tmp / "nope")], self.archive, 7, NOW)
        self.assertEqual(picked, [])
        self.assertEqual([str(p) for p, _ in skipped], ["/", "/storage/shows"])


class RunnerDiag(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.diag = self.tmp / "actions-runner" / "_diag"

    def test_names(self):
        for name in ("Runner_20261201-120000-utc.log", "Worker_20261201-120102-utc.log"):
            self.assertTrue(sd.is_diag_log(name), name)
        for name in (".runner", "Runner_x.json", "pages", "blocks.db.log"):
            self.assertFalse(sd.is_diag_log(name), name)

    def test_old_closed_logs_only_and_not_subfolders(self):
        make(self.diag / "Runner_20261101-000000-utc.log", 30)
        make(self.diag / "Worker_20261105-000000-utc.log", 25)
        busy = make(self.diag / "Runner_20261110-000000-utc.log", 20)    # the listener still writes it
        make(self.diag / "Worker_20261217-000000-utc.log", 0.5)          # newest, under a day old
        make(self.diag / "pages" / "step_1.log", 30)                     # subfolder: not entered
        make(self.diag / "pages" / "step_2.log", 31)
        st = os.stat(busy)
        picked, skipped = sd.select([self.diag], self.tmp / "archive", 7, NOW, {(st.st_dev, st.st_ino)},
                                    is_log=sd.is_diag_log, recurse=False)
        self.assertEqual(sorted(p.name for p, _ in picked),
                         ["Runner_20261101-000000-utc.log", "Worker_20261105-000000-utc.log"])
        self.assertEqual(skipped, [(busy, "a program still has it open")])


class Caches(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.dev = os.stat(self.tmp).st_dev
        patches = [mock.patch.object(sd, "PIP_CACHES", (str(self.tmp / "root/.cache/pip"),
                                                        str(self.tmp / "home/*/.cache/pip"))),
                   mock.patch.object(sd, "CRASH_DIR", str(self.tmp / "crash"))]
        for pt in patches:
            pt.start()
            self.addCleanup(pt.stop)

    def test_pip_caches(self):
        make(self.tmp / "root/.cache/pip/http/a", 5, "x" * 3000)
        make(self.tmp / "home/ann/.cache/pip/wheels/b.whl", 5, "x" * 2000)
        make(self.tmp / "home/bob/.cache/pip/http/c", 5)
        make(self.tmp / "home/bob/.cache/pip/http/d", 0.01)                  # pip is using it right now
        open_one = make(self.tmp / "home/cat/.cache/pip/http/e", 5)
        target = make(self.tmp / "elsewhere/pip/f", 5)
        (self.tmp / "home/dan/.cache").mkdir(parents=True)
        os.symlink(target.parent, self.tmp / "home/dan/.cache/pip")       # a link: never followed
        st = os.stat(open_one)
        picked, skipped = sd.pip_caches(self.dev, NOW, {(st.st_dev, st.st_ino)})
        self.assertEqual([(str(p.relative_to(self.tmp)), n) for p, n in picked],
                         [("home/ann/.cache/pip", 2000), ("root/.cache/pip", 3000)])
        self.assertEqual([(str(p.relative_to(self.tmp)), why) for p, why in skipped],
                         [("home/bob/.cache/pip", "used in the last hour"),
                          ("home/cat/.cache/pip", "a program has a file there open"),
                          ("home/dan/.cache/pip", "a link, or not on the SD card")])
        picked, skipped = sd.pip_caches(self.dev + 1, NOW)                  # not on the SD card
        self.assertEqual(picked, [])
        self.assertEqual({why for _, why in skipped}, {"a link, or not on the SD card"})

    def test_crash_reports(self):
        old = make(self.tmp / "crash/_usr_bin_x.1000.crash", 10)
        make(self.tmp / "crash/_usr_bin_y.1000.crash", 2)                    # younger than 7 days
        busy = make(self.tmp / "crash/_usr_bin_z.0.crash", 20)
        make(self.tmp / "crash/sub/old.crash", 30)                           # only the folder itself
        st = os.stat(busy)
        self.assertEqual([p for p, _ in sd.old_crash_reports(self.dev, NOW, {(st.st_dev, st.st_ino)})], [old])
        self.assertEqual(sd.old_crash_reports(self.dev + 1, NOW), [])          # not on the SD card


class BiggestFiles(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_three_biggest_on_this_filesystem_only(self):
        make(self.tmp / "a" / "small", 1, "x" * 10)
        make(self.tmp / "a" / "big", 1, "x" * 5000)
        make(self.tmp / "b" / "c" / "bigger", 1, "x" * 7000)
        make(self.tmp / "medium", 1, "x" * 3000)
        make(self.tmp / "tiny", 1, "x" * 5)
        make(self.tmp / "mnt" / "drive" / "movie.mkv", 1, "x" * 90000)       # another filesystem
        make(self.tmp / "handled" / "cache.bin", 1, "x" * 80000)             # in skip
        os.symlink(self.tmp / "mnt", self.tmp / "link")                      # a link: not followed
        real = os.lstat
        mnt = str(self.tmp / "mnt")

        def lstat(path, *a, **kw):
            st = real(path, *a, **kw)
            if str(path) == mnt or str(path).startswith(mnt + os.sep):
                return os.stat_result((st.st_mode, st.st_ino, st.st_dev + 1, st.st_nlink, st.st_uid,
                                       st.st_gid, st.st_size, int(st.st_atime), int(st.st_mtime),
                                       int(st.st_ctime)))
            return st

        with mock.patch.object(sd.os, "lstat", lstat):
            got = sd.biggest_files(self.tmp, [self.tmp / "handled"])
        self.assertEqual([(n, str(Path(p).relative_to(self.tmp))) for n, p in got],
                         [(7000, "b/c/bigger"), (5000, "a/big"), (3000, "medium")])

    def test_short_path(self):
        self.assertEqual(sd.short_path("/var/swap"), "/var/swap")
        self.assertEqual(sd.short_path("/usr/local/lib/python3.13/dist-packages/foo/_bundled/claude"),
                         "…/_bundled/claude")


class ArchiveFiles(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.when = time.mktime((2026, 11, 3, 4, 5, 6, 0, 0, -1))

    def test_archive_path(self):
        src = self.tmp / "var" / "log" / "syslog.1"
        got = sd.archive_path("/arch", src, self.when)
        self.assertEqual(str(got), f"/arch/2026-11{self.tmp}/var/log/syslog.1.20261103-040506.gz")
        gz = sd.archive_path("/arch", src.with_name("syslog.2.gz"), self.when)
        self.assertEqual(gz.name, "syslog.2.20261103-040506.gz")

    def test_archive_path_never_overwrites(self):
        arch = self.tmp / "arch"
        src = Path("/var/log/syslog.1")
        first = sd.archive_path(arch, src, self.when)
        first.parent.mkdir(parents=True)
        first.write_bytes(b"x")
        self.assertEqual(sd.archive_path(arch, src, self.when).name, "syslog.1.20261103-040506-1.gz")

    def test_plain_log_is_gzipped_with_its_mode_and_time(self):
        src = make(self.tmp / "logs" / "auth.log.1", 20, "Accepted publickey for pi\n" * 500)
        os.chmod(src, 0o640)
        fst = os.lstat(src)
        dest = sd.archive_path(self.tmp / "arch", src, fst.st_mtime)
        freed = sd.archive_one(src, fst, dest)
        self.assertFalse(src.exists())
        with gzip.open(dest, "rt") as fh:
            self.assertEqual(fh.read(), "Accepted publickey for pi\n" * 500)
        st = os.stat(dest)
        self.assertEqual(stat.S_IMODE(st.st_mode), 0o640)
        self.assertEqual(int(st.st_mtime), int(fst.st_mtime))
        self.assertEqual(freed, 13000 - st.st_size)
        self.assertGreater(freed, 12000)
        self.assertEqual(list(dest.parent.iterdir()), [dest])     # no .part left over

    def test_gz_log_is_moved_as_it_is(self):
        src = self.tmp / "logs" / "syslog.2.gz"
        src.parent.mkdir()
        with gzip.open(src, "wt") as fh:
            fh.write("old\n")
        data = src.read_bytes()
        fst = os.lstat(src)
        dest = sd.archive_path(self.tmp / "arch", src, fst.st_mtime)
        self.assertEqual(sd.archive_one(src, fst, dest), 0)
        self.assertFalse(src.exists())
        self.assertEqual(dest.read_bytes(), data)

    def test_a_log_that_changed_meanwhile_stays(self):
        src = make(self.tmp / "logs" / "x.log.1", 20)
        fst = os.lstat(src)
        make(src, 20, "grown\n" * 999)
        dest = sd.archive_path(self.tmp / "arch", src, fst.st_mtime)
        with self.assertRaises(OSError):
            sd.archive_one(src, fst, dest)
        self.assertTrue(src.exists())
        self.assertEqual(list(dest.parent.iterdir()), [])

    def test_archive_keep_days(self):
        arch = self.tmp / "arch"
        old = make(arch / "2026-01" / "a.log.1.20260101-000000.gz", 200)
        make(arch / "2026-11" / "b.log.1.20261101-000000.gz", 10)
        self.assertEqual(sd.expired_archives(arch, 0, NOW), [])            # 0 = keep forever
        self.assertEqual([p for p, _ in sd.expired_archives(arch, 180, NOW)], [old])


class Settings(unittest.TestCase):
    def test_only_a_root_only_file_counts(self):
        self.assertTrue(sd.trusted(0, 0o100600))
        self.assertTrue(sd.trusted(0, 0o100644))
        self.assertFalse(sd.trusted(1000, 0o100600))
        self.assertFalse(sd.trusted(0, 0o100664))
        self.assertFalse(sd.trusted(0, 0o100646))

    def test_parse(self):
        got = sd.parse_settings(['LOG_ARCHIVE_DAYS=14', 'LOG_ARCHIVE_SOURCES="/var/log /opt/logs"  # SD only',
                                 "export JOURNAL_MAX_SIZE='500M'", "TELEGRAM_BOT_TOKEN=x", "# LOG_ARCHIVE_DIR=/x"])
        self.assertEqual(got, {"LOG_ARCHIVE_DAYS": "14", "LOG_ARCHIVE_SOURCES": "/var/log /opt/logs",
                               "JOURNAL_MAX_SIZE": "500M"})

    def test_environment_wins_and_others_writable_file_is_ignored(self):
        f = Path(tempfile.mkstemp()[1])
        self.addCleanup(f.unlink)
        f.write_text("LOG_ARCHIVE_DAYS=99\n")
        f.chmod(0o666)
        got = sd.read_settings({"JOURNAL_MAX_SIZE": "1G"}, f)
        self.assertEqual(got["LOG_ARCHIVE_DAYS"], "7")
        self.assertEqual(got["JOURNAL_MAX_SIZE"], "1G")

    def test_sizes(self):
        self.assertEqual(sd.parse_size("200M"), 200 * 1024 ** 2)
        self.assertEqual(sd.parse_size("1.5G"), int(1.5 * 1024 ** 3))
        self.assertEqual(sd.parse_size("512"), 512)
        self.assertIsNone(sd.parse_size("lots"))


class Run(unittest.TestCase):
    """main() on a temp folder, with no apt and the journal off: what a dry run and a real run do."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.logs = self.tmp / "logs"
        self.archive = self.tmp / "archive"
        make(self.logs / "syslog", 1)
        make(self.logs / "syslog.1", 2)
        self.old = make(self.logs / "syslog.2", 20, "x" * 100000)
        self.env = {"SD_CLEANUP": "on", "LOG_ARCHIVE_DAYS": "7", "LOG_ARCHIVE_DIR": str(self.archive),
                    "LOG_ARCHIVE_SOURCES": str(self.logs), "LOG_ARCHIVE_KEEP_DAYS": "0",
                    "JOURNAL_MAX_SIZE": "off", "RUNNER_DIAG_DIRS": str(self.tmp / "_diag"),
                    "SD_CACHES": "on", "SD_BIG_FILES": "on"}

    def main(self, *args, root=True):
        out = io.StringIO()
        with mock.patch.dict(os.environ, self.env), mock.patch.object(sd, "SETTINGS_FILE", "/nonexistent"), \
                mock.patch.object(sd, "SD_ROOT", str(self.tmp)), \
                mock.patch.object(sd, "PIP_CACHES", (str(self.tmp / "home/*/.cache/pip"),)), \
                mock.patch.object(sd, "CRASH_DIR", str(self.tmp / "crash")), \
                mock.patch.object(sd.shutil, "which", return_value=None), \
                mock.patch.object(sd.os, "geteuid", return_value=0 if root else 1000), redirect_stdout(out):
            rc = sd.main(list(args))
        return rc, out.getvalue().strip().splitlines()

    def test_dry_run_changes_nothing(self):
        rc, lines = self.main("--dry-run", root=False)
        self.assertEqual(rc, 0)
        self.assertTrue(self.old.exists())
        self.assertFalse(self.archive.exists())
        self.assertIn(f"  would archive {self.old} (98 KB)", "\n".join(lines))
        self.assertTrue(lines[-1].startswith("SD card (dry run): would free about 88 KB (logs 88 KB);"),
                        lines[-1])

    def test_real_run_archives_and_reports(self):
        rc, lines = self.main()
        self.assertEqual(rc, 0, lines)
        self.assertFalse(self.old.exists())
        self.assertTrue((self.logs / "syslog.1").exists())
        self.assertEqual(len(list(self.archive.rglob("syslog.2.*.gz"))), 1)
        self.assertIn(f"Logs: archived 1 rotated log(s) older than 7 days into {self.archive}", lines)
        self.assertRegex(lines[-1], r"^SD card: freed \d+ KB \(logs \d+ KB\); free .+ → .+$")

    def extras(self):
        """A runner log, a pip cache and crash reports, besides the logs of setUp."""
        diag_old = make(self.tmp / "_diag" / "Worker_20261101-000000-utc.log", 30, "w" * 50000)
        make(self.tmp / "_diag" / "Runner_20261216-000000-utc.log", 2)
        pip = make(self.tmp / "home/ann/.cache/pip/http/a", 5, "p" * 20000).parents[1]
        crash_old = make(self.tmp / "crash/_usr_bin_x.1000.crash", 10, "c" * 4000)
        crash_new = make(self.tmp / "crash/_usr_bin_y.1000.crash", 2)
        return diag_old, pip, crash_old, crash_new

    def test_new_steps_dry_run_changes_nothing(self):
        diag_old, pip, crash_old, crash_new = self.extras()
        rc, lines = self.main("--dry-run")
        self.assertEqual(rc, 0, lines)
        for f in (diag_old, pip, crash_old, crash_new, self.old):
            self.assertTrue(f.exists(), f)
        text = "\n".join(lines)
        self.assertIn(f"  would archive {diag_old} (49 KB)", text)
        self.assertIn(f"  would delete {pip} (20 KB, pip download cache)", text)
        self.assertIn(f"  would delete {crash_old} (4 KB, crash report older than 7 days)", text)
        self.assertNotIn(str(crash_new), text)
        self.assertIn("Runner logs: would archive 1 diagnostic log(s) older than 7 days", lines)
        self.assertIn("Caches: would delete 1 pip cache(s) and 1 old crash report(s) (23 KB)", lines)
        self.assertTrue(lines[-1].startswith("SD card (dry run): would free about 155 KB "
                                             "(logs 88 KB, runner logs 44 KB, caches 23 KB);"), lines[-1])

    def test_new_steps_real_run(self):
        diag_old, pip, crash_old, crash_new = self.extras()
        rc, lines = self.main()
        self.assertEqual(rc, 0, lines)
        self.assertFalse(diag_old.exists())
        self.assertEqual(len(list(self.archive.rglob("Worker_20261101-000000-utc.log.*.gz"))), 1)
        self.assertTrue((self.tmp / "_diag" / "Runner_20261216-000000-utc.log").exists())
        self.assertFalse(pip.exists())
        self.assertTrue(pip.parent.exists())                                  # only pip's own folder goes
        self.assertFalse(crash_old.exists())
        self.assertTrue(crash_new.exists())
        self.assertIn("Caches: delete 1 pip cache(s) and 1 old crash report(s) (23 KB)", lines)
        self.assertRegex(lines[-1], r"^SD card: freed \d+ KB \(logs \d+ KB, runner logs \d+ KB, caches 23 KB\)")

    def test_new_steps_off(self):
        diag_old, pip, crash_old, crash_new = self.extras()
        self.env.update(RUNNER_DIAG_DIRS="off", SD_CACHES="off", SD_BIG_FILES="off")
        rc, lines = self.main()
        self.assertEqual(rc, 0, lines)
        for f in (diag_old, pip, crash_old, crash_new):
            self.assertTrue(f.exists(), f)
        self.assertIn("Caches: off (SD_CACHES=off)", lines)
        self.assertFalse(any(line.startswith(("Runner logs:", "Biggest files")) for line in lines), lines)
        self.assertNotIn("biggest:", lines[-1])

    def test_biggest_files_are_only_reported(self):
        big = make(self.tmp / "data" / "backup.img", 30, "b" * 300000)
        rc, lines = self.main()
        self.assertEqual(rc, 0, lines)
        self.assertTrue(big.exists())
        self.assertTrue(any(line.startswith("Biggest files on the SD card (report only, nothing deleted): "
                                            f"{big} 293 KB") for line in lines), lines)
        self.assertIn(f"; biggest: {big} 293 KB, ", lines[-1])

    def test_real_run_needs_root(self):
        rc, lines = self.main(root=False)
        self.assertEqual(rc, 2)
        self.assertTrue(self.old.exists())

    def test_off(self):
        self.env["SD_CLEANUP"] = "off"
        rc, lines = self.main()
        self.assertEqual((rc, lines), (0, ["SD card clean-up: off (SD_CLEANUP=off)"]))
        self.assertTrue(self.old.exists())


class WeeklyStep(unittest.TestCase):
    """Step 5b of pi-weekly-maintenance.sh, run on its own with a stand-in sd_cleanup.py."""

    def run_step(self, fake_body: str):
        text = (Path(HERE).parent / "pi-weekly-maintenance.sh").read_text()
        start = text.index('log "STEP 5b')
        step = text[start: text.index("# STEP 6 —", start)]
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        fake = tmp / "sd_cleanup.py"
        fake.write_text(fake_body)
        script = tmp / "step.sh"
        script.write_text(
            "set -euo pipefail\n"
            f"LOGFILE={tmp}/log; SETTINGS_FILE={tmp}/settings; SD_CLEANUP_SCRIPT={fake}; SD_LINE=''\n"
            'log() { :; }; ok() { echo "OK $*"; }; warn() { echo "WARN $*"; }\n'
            + step + 'echo "LINE $SD_LINE"\n')
        return subprocess.run(["bash", str(script)], capture_output=True, text=True)

    def test_summary_line_goes_to_the_report(self):
        r = self.run_step('print("Logs: archived 2")\nprint("SD card: freed 1.0 GB; free 2.0 GB → 3.0 GB")\n')
        self.assertEqual(r.stdout.splitlines(), ["OK SD card: freed 1.0 GB; free 2.0 GB → 3.0 GB",
                                                 "LINE SD card: freed 1.0 GB; free 2.0 GB → 3.0 GB"], r.stderr)

    def test_a_failed_clean_up_is_a_warning_not_the_end_of_the_run(self):
        r = self.run_step('import sys\nprint("SD card: freed 0 B; free 2.0 GB → 2.0 GB")\nsys.exit(1)\n')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.stdout.startswith("WARN SD card clean-up had problems (exit 1): SD card: freed 0 B"))
        self.assertIn("LINE SD card clean-up had problems, see the maintenance log", r.stdout)


class WeeklyDockerStep(unittest.TestCase):
    """Step 4 of pi-weekly-maintenance.sh with a stand-in docker and df: what it prunes and the line it reports."""

    def run_step(self, prune_images: str):
        text = (Path(HERE).parent / "pi-weekly-maintenance.sh").read_text()
        helpers = text[text.index("# Bytes used on the filesystem"): text.index("run_cmd() {")]
        start = text.index('log "STEP 4')
        step = text[start: text.index("# STEP 5 —", start)]
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "used").write_text("5000000000")
        script = tmp / "step.sh"
        script.write_text(
            "set -euo pipefail\nIFS=$'\\n\\t'\n" + helpers +
            f"T={tmp}; LOGFILE=$T/log; PRUNE_IMAGES={prune_images}; PRUNE_IMAGE_MAX_AGE=168h; PRUNE_VOLUMES=false\n"
            'DOCKER_LINE=""\n'
            'log() { :; }; ok() { echo "OK $*"; }; warn() { echo "WARN $*"; }; err() { echo "ERR $*"; }\n'
            'run_cmd() { eval "$@"; }\n'
            'docker() { case "$1" in info) echo "$T";; ps|system) :;; *) local IFS=" "; echo "$*" >> "$T/calls";; esac; }\n'
            # df: 5.0 GB used before the prunes, 1.3 GB less after
            'used_bytes() { local n; n=$(cat "$T/used"); echo "$n"; echo $((n - 1300000000)) > "$T/used"; }\n'
            + step + 'echo "LINE $DOCKER_LINE"\n'
            "echo \"MD $(md_escape 'biggest: …/_bundled/claude 278.7 MB, a*b [c] `d`')\"\n")
        r = subprocess.run(["bash", str(script)], capture_output=True, text=True)
        calls = (tmp / "calls").read_text().splitlines() if (tmp / "calls").exists() else []
        return r, calls

    def test_old_images_and_build_cache_are_pruned_and_reported(self):
        r, calls = self.run_step("true")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(calls, ["image prune -a -f --filter until=168h", "builder prune -f --filter until=168h",
                                 "network prune -f"])
        lines = r.stdout.splitlines()
        self.assertIn("LINE Docker: freed 1.2 GB (stopped containers, old images, build cache)", lines)
        self.assertIn("MD biggest: …/\\_bundled/claude 278.7 MB, a\\*b \\[c] \\`d\\`", lines)

    def test_no_image_prune_no_build_cache_prune(self):
        r, calls = self.run_step("false")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(calls, ["network prune -f"])
        self.assertIn("LINE Docker: freed 1.2 GB (stopped containers)", r.stdout.splitlines())


if __name__ == "__main__":
    unittest.main()
