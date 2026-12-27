"""Tests for the faster start after a power cut: scripts/install-fast-boot.sh and scripts/boot/. Docker, systemd
and the paths are stand-ins; nothing here touches the machine."""
from __future__ import annotations

import importlib.util
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("boot_priority", SCRIPTS / "boot" / "boot_priority.py")
bp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bp)

OLD_RULE = "[Unit]\nRequiresMountsFor=/storage/movies /storage/shows\nAfter=remote-fs.target local-fs.target\n"


class Priority(unittest.TestCase):
    def setUp(self):
        self.ps = {"plex": "Up 5 seconds (health: starting)", "jellyfin": "Up 5 seconds (health: starting)",
                   "pihole": "Up 5 seconds (healthy)", "sonarr": "Up 5 seconds (health: starting)", "watchsync": "Up 5 seconds"}
        self.weights = {"plex": 174, "jellyfin": 100, "pihole": 100, "sonarr": 80, "watchsync": 30}
        self.answers = True
        self.waited = ["plex", "jellyfin"]
        for name, fake in (("containers", lambda: {n: (n, s) for n, s in self.ps.items()} if self.answers else None),
                           ("installed", lambda names: self.waited), ("weight_of", self.weights.get),
                           ("set_weight", lambda c, w: self.weights.__setitem__(c, w) or True)):
            p = mock.patch.object(bp, name, fake)
            p.start()
            self.addCleanup(p.stop)
        self.normal = dict(self.weights)
        self.boot = bp.Boot()

    def test_background_apps_step_back_until_both_players_are_ready(self):
        self.boot.tick(60)
        self.assertEqual(self.weights, {**self.normal, "sonarr": bp.LOW, "watchsync": bp.LOW})
        self.ps["plex"] = "Up 2 minutes (healthy)"
        self.boot.tick(200)
        self.assertEqual(self.weights["sonarr"], bp.LOW)
        self.ps["jellyfin"] = "Up 5 minutes (healthy)"
        self.boot.tick(400)
        self.assertEqual(self.weights, self.normal)

    def test_the_share_comes_back_even_if_jellyfin_never_gets_ready(self):
        self.boot.tick(60)
        self.boot.tick(bp.GIVE_UP)
        self.assertEqual(self.weights, self.normal)
        self.boot.tick(bp.GIVE_UP + 10)
        self.assertEqual(self.weights, self.normal)

    def test_docker_restarting_midway(self):
        """2026-12-25: Docker stopped 20 s after its start and started all containers again."""
        self.answers = False
        self.boot.tick(40)
        self.assertFalse(self.boot.over)        # no answer is not "nothing to wait for"
        self.answers = True
        self.boot.tick(50)
        self.weights["sonarr"] = 80             # restarted: its own weight again
        self.boot.tick(60)
        self.assertEqual(self.weights["sonarr"], bp.LOW)
        self.answers = False
        self.boot.tick(bp.GIVE_UP)
        self.assertEqual(self.weights, self.normal)

    def test_a_container_away_during_the_restore_is_caught_later(self):
        self.boot.tick(60)
        self.weights.pop("sonarr")
        self.boot.tick(bp.GIVE_UP)
        self.weights["sonarr"] = bp.LOW
        self.boot.tick(bp.GIVE_UP + 10)
        self.assertEqual(self.weights, self.normal)

    def test_without_plex_and_jellyfin_nothing_changes(self):
        self.waited = []
        self.boot.tick(60)
        self.assertEqual(self.weights, self.normal)

    def test_times_are_counted_from_power_on(self):
        self.boot.tick(65)
        self.ps["plex"] = "Up 2 minutes (healthy)"
        self.boot.tick(200)
        text = self.boot.report()
        self.assertRegex(text, r"plex +1:05 +3:20")
        self.assertRegex(text, r"jellyfin +1:05 +-")

    def test_ready(self):
        self.assertTrue(bp.ready("Up 3 minutes (healthy)"))
        self.assertTrue(bp.ready("Up 3 minutes"))
        for s in ("Up 3 seconds (health: starting)", "Up 3 minutes (unhealthy)", "Restarting (1) 5 seconds ago"):
            self.assertFalse(bp.ready(s), s)

    def test_names_match_the_compose_file(self):
        compose = (SCRIPTS.parent / "docker-compose.yml").read_text()
        for name in bp.FIRST + bp.ESSENTIAL:
            self.assertIn(f"container_name: {name}\n", compose)


class PriorityMain(unittest.TestCase):
    def test_a_docker_restart_by_hand_later_changes_nothing(self):
        with mock.patch.object(bp, "uptime", lambda: bp.FRESH + 1), mock.patch.object(bp, "Boot") as boot:
            self.assertEqual(bp.main(), 0)
            boot.assert_not_called()


class Install(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.log = self.root / "log"
        self.log.write_text("")
        self.fake("systemctl", 'echo "$*" >> "$FAKE_LOG"\n[ "$1" = is-active ] && exit "${FAKE_AUTO_RC:-0}"\nexit 0\n')
        self.fake("systemd-escape", 'p="${@: -1}"; s="${2#--suffix=}"; p="${p#/}"; echo "${p//\\//-}.$s"\n')
        self.drop = self.root / "etc/systemd/system/docker.service.d"
        self.drop.mkdir(parents=True)
        self.rule = self.drop / "10-wait-for-storage-pools.conf"
        self.rule.write_text(OLD_RULE)

    def fake(self, name, body):
        f = self.bin / name
        f.write_text("#!/usr/bin/env bash\n" + body)
        f.chmod(f.stat().st_mode | stat.S_IXUSR)

    def go(self, *args, **env):
        e = {**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}", "FAKE_LOG": str(self.log),
             "FAST_BOOT_ROOT": str(self.root), **env}
        p = subprocess.run(["bash", str(SCRIPTS / "install-fast-boot.sh"), *args], env=e, capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p.stdout

    def settings(self):
        return [ln for ln in self.rule.read_text().splitlines() if ln and not ln.startswith("#")]

    def test_docker_starts_the_mounts_but_does_not_wait(self):
        self.go()
        self.assertEqual(self.settings(), ["[Unit]", "Wants=storage-movies.mount storage-shows.mount"])
        self.assertIn("ExecStopPost=-/usr", (self.drop / "20-who-stopped-docker.conf").read_text())
        for f in ("boot_priority.py", "docker-stopped.sh"):
            self.assertEqual((self.root / "usr/local/lib/pi-boot" / f).read_text(), (SCRIPTS / "boot" / f).read_text())

    def test_without_automounts_docker_keeps_waiting(self):
        self.assertIn("not an automount", self.go(FAKE_AUTO_RC="3"))
        self.assertEqual(self.rule.read_text(), OLD_RULE)

    def test_nothing_is_restarted(self):
        self.go()
        self.assertNotRegex(self.log.read_text(), r"(?m)^(re)?start|--now|^stop")

    def test_run_twice_then_removed_gives_the_old_rule_back(self):
        self.go()
        self.go()
        self.go("--remove")
        self.assertEqual(self.rule.read_text(), OLD_RULE)
        self.assertEqual([f.name for f in self.drop.iterdir()], [self.rule.name])
        self.assertFalse((self.root / "etc/systemd/system/pi-boot-priority.service").exists())

    def test_status_shows_the_last_start(self):
        self.assertIn("waits for the media drives", self.go("--status"))
        self.go()
        logs = self.root / "var/log/pi-boot"
        (logs / "start-20261225-134507.txt").write_text("plex 1:05 3:20\n")
        out = self.go("--status")
        self.assertIn("doesn't wait", out)
        self.assertIn("plex 1:05 3:20", out)

    def test_root_never_runs_the_checkouts_files(self):
        self.go()
        unit = (self.root / "etc/systemd/system/pi-boot-priority.service").read_text()
        self.assertIn("ExecStart=/usr/bin/python3 -I /usr/local/lib/pi-boot/boot_priority.py", unit)

    def test_the_gate_protects_what_root_runs(self):
        gate = (SCRIPTS.parent / ".github/scripts/ai-review-gate.sh").read_text()
        self.assertIn("|^scripts/boot/|", next(ln for ln in gate.splitlines() if ln.startswith("PROTECTED=")))


class DockerStopped(unittest.TestCase):
    def test_names_the_program_that_waits_for_the_restart(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        waiting = subprocess.Popen(["sleep", "31.4159"])
        self.addCleanup(waiting.wait)
        self.addCleanup(waiting.kill)
        p = subprocess.run(["sh", str(SCRIPTS / "boot" / "docker-stopped.sh")], env={**os.environ, "PI_BOOT_LOGS": tmp}, timeout=30)
        self.assertEqual(p.returncode, 0)
        (f,) = Path(tmp).iterdir()
        self.assertIn("sleep 31.4159", f.read_text())
        self.assertEqual(f.stat().st_mode & 0o007, 0)      # command lines can hold secrets

    def test_never_fails(self):
        p = subprocess.run(["sh", str(SCRIPTS / "boot" / "docker-stopped.sh")], env={**os.environ, "PI_BOOT_LOGS": "/proc/no"},
                           capture_output=True, timeout=30)
        self.assertEqual(p.returncode, 0)


if __name__ == "__main__":
    unittest.main()
