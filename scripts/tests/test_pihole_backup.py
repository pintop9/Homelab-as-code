"""Tests for scripts/pihole-backup.sh: rotation, refusals, and a real Teleporter round trip.

Run: python3 -m unittest discover -s scripts/tests -v
The round trip needs Docker (plain, or `sudo -n docker`) and starts two throwaway containers,
backup-probe-a and backup-probe-b; without Docker it is skipped.
"""
from __future__ import annotations

import io
import os
import shutil
import stat
import subprocess
import tempfile
import time
import unittest
import zipfile
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "pihole-backup.sh"
IMAGE = "pihole/pihole:2026.11.0"   # same pin as docker-compose.yml

# Stands in for docker: `inspect` says whether the container runs, `exec` streams a small
# Teleporter-shaped zip (what the real export streams out of the container).
FAKE_DOCKER = """#!/usr/bin/env bash
case "$1" in
  inspect) [[ "$FAKE_RUNNING" == yes ]] || { echo "Error: No such object" >&2; exit 1; }; echo true ;;
  exec) [[ -z "${FAKE_HANG:-}" ]] || sleep 30; python3 -I -c '
import io, sys, zipfile
b = io.BytesIO()
with zipfile.ZipFile(b, "w") as z:
    z.writestr("etc/pihole/pihole.toml", "[dns]\\n")
    z.writestr("etc/pihole/gravity.db", "fake")
sys.stdout.buffer.write(b.getvalue())' ;;
  *) exit 1 ;;
esac
"""
FAKE_CURL = """#!/usr/bin/env bash
printf '%s\\n' "$@" >> "$FAKE_CURL_LOG"
"""


def write_exe(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


class BackupWithoutDockerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        write_exe(self.bin / "docker", FAKE_DOCKER)
        write_exe(self.bin / "curl", FAKE_CURL)
        self.dest = self.tmp / "backups"
        self.curl_log = self.tmp / "curl.log"
        env_file = self.tmp / "gsbot.env"
        env_file.write_text("TELEGRAM_BOT_TOKEN=test-token-not-real\nTELEGRAM_ALLOWED_USER_ID=42\n")
        self.env = {
            **os.environ,
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "FAKE_RUNNING": "yes",
            "FAKE_CURL_LOG": str(self.curl_log),
            "PIHOLE_BACKUP_NOTIFY_ENV": str(env_file),
            "PIHOLE_BACKUP_DIR": str(self.dest),
            "PIHOLE_BACKUP_MOUNT": "/",       # always a mountpoint
            "PIHOLE_LIVE_DIR": "/proc",       # never on the same filesystem as a temp dir
            "PIHOLE_BACKUP_KEEP": "3",
        }

    def run_backup(self, **env: str) -> subprocess.CompletedProcess:
        return subprocess.run(["bash", str(SCRIPT)], env={**self.env, **env},
                              capture_output=True, text=True, timeout=60)

    def assert_refused(self, result: subprocess.CompletedProcess, why: str) -> None:
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(why, result.stderr)
        self.assertIn("Pi-hole backup failed", self.curl_log.read_text())

    def test_keeps_newest_and_deletes_only_its_own_files(self) -> None:
        self.dest.mkdir()
        old = ["pihole-teleporter-2026-01-04.zip", "pihole-teleporter-2026-01-11.zip",
               "pihole-teleporter-2026-01-18.zip", "pihole-teleporter-2026-01-25.zip"]
        others = ["notes.txt", "pihole-teleporter-manual.zip", "pihole-teleporter-2026-01-04.zip.bak",
                  "pi-hole_abc_teleporter_2026-01-01_00-00-00_UTC.zip"]
        for name in old + others:
            (self.dest / name).write_text("x")
        result = self.run_backup()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        today = time.strftime("pihole-teleporter-%Y-%m-%d.zip")
        expected = {today, "pihole-teleporter-2026-01-25.zip", "pihole-teleporter-2026-01-18.zip",
                    *others, ".backup.lock"}
        self.assertEqual({p.name for p in self.dest.iterdir()}, expected)
        with zipfile.ZipFile(self.dest / today) as z:
            self.assertIn("etc/pihole/gravity.db", z.namelist())
        self.assertFalse(self.curl_log.exists())   # no Telegram message when it works

    def test_refuses_the_same_drive_as_pihole(self) -> None:
        result = self.run_backup(PIHOLE_LIVE_DIR=str(self.tmp))
        self.assert_refused(result, "same drive as Pi-hole's data")
        self.assertEqual(list(self.dest.iterdir()), [])

    def test_refuses_when_the_drive_isnt_mounted(self) -> None:
        result = self.run_backup(PIHOLE_BACKUP_MOUNT=str(self.tmp))
        self.assert_refused(result, "isn't mounted")
        self.assertFalse(self.dest.exists())

    def test_a_hung_export_fails_with_a_message(self) -> None:
        # 2026-12-20: Docker was busy and the export hung until systemd killed it, silently
        result = self.run_backup(FAKE_HANG="1", PIHOLE_BACKUP_EXPORT_TIMEOUT="1")
        self.assert_refused(result, "took over 1s")
        self.assertIn("took over 1s", self.curl_log.read_text())   # told on Telegram
        self.assertEqual(list(self.dest.glob("*.part")), [])

    def test_refuses_without_the_container(self) -> None:
        result = self.run_backup(FAKE_RUNNING="no")
        self.assert_refused(result, "isn't running")
        self.assertFalse(self.dest.exists())

    def test_restore_refuses_a_file_that_isnt_a_teleporter_zip(self) -> None:
        bad = self.tmp / "bad.zip"
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("hello.txt", "hi")
        bad.write_bytes(buf.getvalue())
        result = subprocess.run(["bash", str(SCRIPT), "--restore", str(bad), "--yes"],
                                env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 1)
        self.assertIn("missing etc/pihole/gravity.db, etc/pihole/pihole.toml", result.stderr)


def docker_cmd() -> list[str] | None:
    for cmd in (["docker"], ["sudo", "-n", "docker"]):
        try:
            if subprocess.run([*cmd, "info"], capture_output=True, timeout=30).returncode == 0:
                return cmd
        except (OSError, subprocess.TimeoutExpired):
            pass
    return None


DOCKER = docker_cmd()
PROBES = ("backup-probe-a", "backup-probe-b")
ALLOW, DENY = "allowed.backup-probe.example.com", "denied.backup-probe.example.com"
ADLIST = "https://lists.backup-probe.example.com/hosts.txt"
PASSWORD = "probe-pass-not-real"


@unittest.skipIf(DOCKER is None, "no docker")
class RoundTripTest(unittest.TestCase):
    """Export from one real Pi-hole, import into a fresh one, check the entries came along."""

    def docker(self, *args: str, check: bool = True, **kw) -> subprocess.CompletedProcess:
        result = subprocess.run([*DOCKER, *args], capture_output=True, text=True, timeout=300, **kw)
        if check:
            self.assertEqual(result.returncode, 0, f"docker {args}: {result.stdout}{result.stderr}")
        return result

    def sql(self, name: str, query: str) -> str:
        return self.docker("exec", name, "pihole-FTL", "sqlite3", "/etc/pihole/gravity.db", query).stdout

    def start(self, name: str) -> None:
        self.docker("rm", "-f", name, check=False)
        self.addCleanup(self.docker, "rm", "-f", name, check=False)
        self.docker("run", "-d", "--name", name, "-e", "TZ=UTC",
                    "-e", "FTLCONF_dns_upstreams=127.0.0.1", IMAGE)
        deadline = time.time() + 180   # FTL's first start runs gravity once
        while time.time() < deadline:
            status = self.docker("exec", name, "pihole", "status", check=False).stdout
            if "blocking is enabled" in status:
                return
            time.sleep(2)
        self.fail(f"{name} never came up")

    def test_round_trip(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        bindir = tmp / "bin"
        bindir.mkdir()
        if DOCKER != ["docker"]:   # the script calls plain docker; this sandbox needs sudo
            write_exe(bindir / "docker", '#!/bin/sh\nexec sudo -n docker "$@"\n')
        env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}",
               "PIHOLE_BACKUP_DIR": str(tmp / "backups"), "PIHOLE_BACKUP_MOUNT": "/",
               "PIHOLE_LIVE_DIR": "/proc", "PIHOLE_BACKUP_NOTIFY_ENV": "/nonexistent"}

        a, b = PROBES
        self.start(a)
        self.docker("exec", a, "pihole", "allow", ALLOW)
        self.docker("exec", a, "pihole", "deny", DENY)
        self.sql(a, f"INSERT INTO adlist (address, enabled, comment) VALUES ('{ADLIST}', 1, 'probe');")
        self.docker("exec", a, "pihole-FTL", "--config", "dns.blockTTL", "7")
        self.docker("exec", a, "pihole", "setpassword", PASSWORD)

        out = subprocess.run(["bash", str(SCRIPT)], env={**env, "PIHOLE_CONTAINER": a},
                             capture_output=True, text=True, timeout=300)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        zips = list((tmp / "backups").glob("pihole-teleporter-*.zip"))
        self.assertEqual(len(zips), 1)

        self.start(b)
        self.assertNotIn(DENY, self.sql(b, "SELECT domain FROM domainlist;"))
        out = subprocess.run(["bash", str(SCRIPT), "--restore", str(zips[0]), "--yes"],
                             env={**env, "PIHOLE_CONTAINER": b}, capture_output=True, text=True,
                             timeout=300)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("Imported etc/pihole/gravity.db->domainlist", out.stdout)

        # type 0 = exact allow, 1 = exact deny
        domains = self.sql(b, "SELECT type, domain FROM domainlist ORDER BY type;").split()
        self.assertEqual(domains, [f"0|{ALLOW}", f"1|{DENY}"])
        self.assertIn(ADLIST, self.sql(b, "SELECT address FROM adlist;"))
        ttl = self.docker("exec", b, "pihole-FTL", "--config", "dns.blockTTL").stdout.split()
        self.assertEqual(ttl[-1], "7")
        # The running FTL took the restored password hash. The import writes pihole.toml from a
        # separate process; the running FTL notices the change and reloads it a moment later.
        deadline = time.time() + 30
        while True:
            auth = self.docker("exec", b, "curl", "-s", "-X", "POST", "http://127.0.0.1/api/auth",
                               "-d", f'{{"password":"{PASSWORD}"}}').stdout.replace(" ", "")
            if '"valid":true' in auth or time.time() > deadline:
                break
            time.sleep(1)
        self.assertIn('"valid":true', auth)


if __name__ == "__main__":
    unittest.main()
