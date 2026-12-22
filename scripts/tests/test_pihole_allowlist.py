"""Tests for scripts/pihole-allowlist.sh and the allowlist file it reads.

Run: python3 -m unittest discover -s scripts/tests -v
The fake-docker tests run anywhere, the Pi's test runner included. The real round trip needs Docker
(plain, or `sudo -n docker`) and the pinned Pi-hole image; it starts a throwaway container,
allowlist-probe, blocks two names with a local file:// list (nothing is downloaded), allows one with
the script and checks Pi-hole really stops blocking it. Without Docker or the image it is skipped.
"""
from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "pihole-allowlist.sh"
ALLOW = ROOT / "config" / "pihole" / "allowlist.txt"
NEVER_BLOCK = ROOT / "config" / "pihole" / "never-block.txt"
COMPOSE = ROOT / "docker-compose.yml"

# Stands in for docker. gravity.db's domainlist table is a text file of "type|domain" lines;
# FAKE_RELOAD_RC is what `pihole reloadlists` exits with.
FAKE_DOCKER = r"""#!/usr/bin/env bash
db="$FAKE_DB"
case "$1" in
  info) exit 0 ;;
  inspect) [[ "$FAKE_RUNNING" == yes ]] && echo true || { echo "Error: No such object" >&2; exit 1; } ;;
  exec)
    shift 2
    printf '%s\n' "$*" >> "$FAKE_LOG"
    if [[ "$1" == pihole && "$2" == reloadlists ]]; then
      [[ "${FAKE_RELOAD_RC:-0}" == 0 ]] || { echo "reload broke"; exit "$FAKE_RELOAD_RC"; }
      exit 0
    fi
    q="$4"
    case "$q" in
      "SELECT domain FROM domainlist WHERE type = "[01])
        [[ -n "${FAKE_READ_FAILS:-}" ]] && exit 1
        t=${q##* }; grep "^$t|" "$db" | cut -d'|' -f2 || true ;;
      INSERT*) d=$(sed -E "s/.*VALUES \(0, '([^']*)'.*/\1/" <<<"$q"); echo "0|$d" >> "$db" ;;
      *) exit 1 ;;
    esac ;;
  *) exit 1 ;;
esac
"""


def write_exe(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def entries(path: Path) -> list[str]:
    return [ln.split()[0] for ln in path.read_text().splitlines()
            if ln.strip() and not ln.lstrip().startswith("#")]


class AllowlistFileTest(unittest.TestCase):
    def test_every_entry_is_a_lower_case_domain_listed_once(self) -> None:
        doms = entries(ALLOW)
        self.assertTrue(doms, "allowlist.txt lists nothing")
        self.assertEqual(len(doms), len(set(doms)), "a domain appears twice")
        for d in doms:
            self.assertRegex(d, r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")

    def test_every_entry_is_also_watched_by_the_weekly_never_block_check(self) -> None:
        # the weekly check then still says which blocklist would have blocked an allowed name
        self.assertLessEqual(set(entries(ALLOW)), set(entries(NEVER_BLOCK)))


class FakeDockerTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        (tmp / "bin").mkdir()
        write_exe(tmp / "bin" / "docker", FAKE_DOCKER)
        self.db = tmp / "domainlist.txt"
        self.db.write_text("0|mine.example.org\n")     # one the owner allowed in the admin page
        self.log = tmp / "docker.log"
        self.log.write_text("")
        self.allow = tmp / "allowlist.txt"
        self.env = {**os.environ, "PATH": f"{tmp / 'bin'}:{os.environ['PATH']}",
                    "FAKE_DB": str(self.db), "FAKE_LOG": str(self.log), "FAKE_RUNNING": "yes",
                    "PIHOLE_ALLOWLIST_FILE": str(self.allow)}

    def run_script(self, *args: str, **env: str) -> subprocess.CompletedProcess:
        return subprocess.run(["bash", str(SCRIPT), *args], env={**self.env, **env},
                              capture_output=True, text=True, timeout=60)

    def reloads(self) -> int:
        return self.log.read_text().count("pihole reloadlists")

    def test_adds_the_missing_domains_and_reloads_once(self) -> None:
        self.allow.write_text("# note\n\napi.telegram.org   the Telegram bot\ngithub.com\n")
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.db.read_text().splitlines(),
                         ["0|mine.example.org", "0|api.telegram.org", "0|github.com"])
        log = self.log.read_text()
        self.assertIn("the Telegram bot (config/pihole/allowlist.txt)", log)
        self.assertIn("added by the repo (config/pihole/allowlist.txt)", log)
        self.assertEqual(self.reloads(), 1)
        self.assertEqual(r.stdout.strip().splitlines()[-1],
                         "Pi-hole allowlist: added api.telegram.org github.com")

    def test_second_run_changes_nothing(self) -> None:
        self.allow.write_text("github.com\n")
        self.run_script()
        before = self.db.read_text()
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.db.read_text(), before)
        self.assertEqual(self.reloads(), 1)
        self.assertIn("all 1 from allowlist.txt are there", r.stdout)

    def test_owner_entries_are_never_touched(self) -> None:
        self.allow.write_text("mine.example.org\n")
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("INSERT", self.log.read_text())
        self.assertEqual(self.reloads(), 0)

    def test_a_domain_on_the_owners_deny_list_is_left_alone(self) -> None:
        self.db.write_text("1|plex.tv\n")
        self.allow.write_text("plex.tv\ngithub.com\n")
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("plex.tv'", self.log.read_text())
        self.assertIn("0|github.com", self.db.read_text())
        self.assertNotIn("0|plex.tv", self.db.read_text())
        self.assertIn("left alone, on your own deny list: plex.tv", r.stdout)
        # and it doesn't count as missing, so deploys don't try again and again
        r = self.run_script("--check")
        self.assertNotIn("missing:", r.stdout)

    def test_check_says_what_is_missing_and_changes_nothing(self) -> None:
        self.allow.write_text("github.com\nmine.example.org\n")
        r = self.run_script("--check")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("missing: github.com", r.stdout)
        self.assertNotIn("missing: mine.example.org", r.stdout)
        self.assertIn("1 of 2 missing", r.stdout)
        self.assertNotIn("INSERT", self.log.read_text())
        self.assertEqual(self.reloads(), 0)

    def test_check_reads_the_real_file(self) -> None:
        r = self.run_script("--check", PIHOLE_ALLOWLIST_FILE=str(ALLOW))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for d in entries(ALLOW):
            self.assertIn(f"missing: {d}", r.stdout)

    def test_failed_reload_is_reported(self) -> None:
        self.allow.write_text("github.com\n")
        r = self.run_script(FAKE_RELOAD_RC="3")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("couldn't reload its lists", r.stdout.strip().splitlines()[-1])

    def test_unreadable_database_changes_nothing(self) -> None:
        self.allow.write_text("github.com\n")
        r = self.run_script(FAKE_READ_FAILS="1")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("can't read the allowlist", r.stdout)
        self.assertNotIn("INSERT", self.log.read_text())

    def test_pihole_not_running_changes_nothing(self) -> None:
        self.allow.write_text("github.com\n")
        r = self.run_script(FAKE_RUNNING="no")
        self.assertEqual(r.returncode, 2)
        self.assertIn("isn't running, nothing changed", r.stdout)
        self.assertEqual(self.log.read_text(), "")

    def test_empty_file_does_nothing(self) -> None:
        self.allow.write_text("# only comments\n\n")
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("lists none, nothing to do", r.stdout)
        self.assertNotIn("INSERT", self.log.read_text())

    def test_refuses_anything_but_one_exact_lower_case_domain(self) -> None:
        for bad in ["*.github.com", "GitHub.com", "github", "(\\.|^)github\\.com$", "github.com'",
                    "https://github.com", "-bad.example.org", "1.1.1.1", "a..b.org",
                    "github.com it's", "x" * 64 + ".org"]:
            with self.subTest(bad=bad):
                self.allow.write_text(bad + "\n")
                r = self.run_script()
                self.assertEqual(r.returncode, 2, r.stdout)
                self.assertIn("line 1 of allowlist.txt", r.stdout)
                self.assertEqual(self.log.read_text(), "")

    def test_refuses_a_domain_listed_twice(self) -> None:
        self.allow.write_text("github.com\nplex.tv\ngithub.com  again\n")
        r = self.run_script()
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertIn("line 3 of allowlist.txt: github.com is listed twice", r.stdout)


def docker_cmd() -> list[str] | None:
    for cmd in (["docker"], ["sudo", "-n", "docker"]):
        try:
            if subprocess.run([*cmd, "info"], capture_output=True, timeout=20).returncode == 0:
                return cmd
        except (OSError, subprocess.TimeoutExpired):
            pass
    return None


def pinned_image() -> str:
    m = re.search(r"image:\s*(pihole/pihole:\S+)", COMPOSE.read_text())
    assert m, "no pihole image in docker-compose.yml"
    return m.group(1)


class RealPiholeTest(unittest.TestCase):
    """The real gravity.db and FTL: an allowed name stops being blocked, with nothing downloaded."""
    NAME = "allowlist-probe"

    @classmethod
    def setUpClass(cls) -> None:
        cls.docker = docker_cmd()
        if not cls.docker:
            raise unittest.SkipTest("no docker")
        cls.image = pinned_image()
        if subprocess.run([*cls.docker, "image", "inspect", cls.image],
                          capture_output=True).returncode != 0:
            raise unittest.SkipTest(f"{cls.image} isn't pulled")
        subprocess.run([*cls.docker, "rm", "-f", cls.NAME], capture_output=True)
        subprocess.run([*cls.docker, "run", "-d", "--name", cls.NAME,
                        "-e", "FTLCONF_dns_upstreams=127.0.0.1#9", cls.image],
                       check=True, capture_output=True)
        # wait for the image's own health check: its start-up creates gravity.db first
        deadline = time.time() + 120
        while time.time() < deadline:
            h = subprocess.run([*cls.docker, "inspect", "-f", "{{.State.Health.Status}}", cls.NAME],
                               capture_output=True, text=True)
            if h.stdout.strip() == "healthy" and cls.sql("SELECT count(*) FROM domainlist").returncode == 0:
                break
            time.sleep(2)
        else:
            raise unittest.SkipTest("Pi-hole didn't come up")
        # block two names with a local list, as a real blocklist would
        cls.exec("sh", "-c", "printf '||ads.allowlist-probe.test^\\n||trk.allowlist-probe.test^\\n'"
                 " > /etc/pihole/probe-list.txt && chmod 644 /etc/pihole/probe-list.txt")
        cls.sql("INSERT INTO adlist (address, enabled) VALUES ('file:///etc/pihole/probe-list.txt', 1)")
        g = cls.exec("pihole", "-g")
        if g.returncode != 0:
            raise unittest.SkipTest("gravity didn't build: " + g.stdout[-300:])

    @classmethod
    def tearDownClass(cls) -> None:
        subprocess.run([*cls.docker, "rm", "-f", cls.NAME], capture_output=True)

    @classmethod
    def exec(cls, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([*cls.docker, "exec", cls.NAME, *args],
                              capture_output=True, text=True, timeout=300)

    @classmethod
    def sql(cls, q: str) -> subprocess.CompletedProcess:
        return cls.exec("pihole-FTL", "sqlite3", "/etc/pihole/gravity.db", q)

    def blocked(self, name: str) -> bool:
        # blocking mode NULL answers 0.0.0.0; an allowed name goes upstream (none here: no 0.0.0.0)
        dig = self.exec("dig", "+short", "+time=3", "+tries=1", "@127.0.0.1", name)
        return dig.stdout.strip() == "0.0.0.0"

    def run_script(self, allow: Path, *args: str) -> subprocess.CompletedProcess:
        env = {**os.environ, "PIHOLE_CONTAINER": self.NAME, "PIHOLE_ALLOWLIST_FILE": str(allow)}
        return subprocess.run(["bash", str(SCRIPT), *args], env=env, capture_output=True,
                              text=True, timeout=300)

    def test_round_trip(self) -> None:
        self.assertTrue(self.blocked("ads.allowlist-probe.test"))
        self.assertTrue(self.blocked("trk.allowlist-probe.test"))
        with tempfile.TemporaryDirectory() as d:
            allow = Path(d) / "allowlist.txt"
            allow.write_text("ads.allowlist-probe.test  Probe\n")
            r = self.run_script(allow, "--check")
            self.assertIn("missing: ads.allowlist-probe.test", r.stdout)
            r = self.run_script(allow)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual(r.stdout.strip().splitlines()[-1],
                             "Pi-hole allowlist: added ads.allowlist-probe.test")
            row = self.sql("SELECT d.type, d.enabled, d.comment, g.group_id FROM domainlist d JOIN"
                           " domainlist_by_group g ON g.domainlist_id = d.id"
                           " WHERE d.domain = 'ads.allowlist-probe.test'")
            self.assertEqual(row.stdout.strip(), "0|1|Probe (config/pihole/allowlist.txt)|0")
            # Pi-hole took it at once (no restart, no gravity rebuild); the other name stays blocked
            self.assertFalse(self.blocked("ads.allowlist-probe.test"))
            self.assertTrue(self.blocked("trk.allowlist-probe.test"))

            # switched off in the admin page: the next run leaves it off and doesn't reload
            self.sql("UPDATE domainlist SET enabled = 0 WHERE domain = 'ads.allowlist-probe.test'")
            r = self.run_script(allow)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("are there", r.stdout)
            self.assertEqual(self.sql("SELECT enabled FROM domainlist WHERE domain ="
                                      " 'ads.allowlist-probe.test'").stdout.strip(), "0")

            # a name on the owner's own deny list is left alone
            self.sql("INSERT INTO domainlist (type, domain) VALUES (1, 'trk.allowlist-probe.test')")
            allow.write_text("trk.allowlist-probe.test\n")
            r = self.run_script(allow)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("on your own deny list: trk.allowlist-probe.test", r.stdout)
            self.assertEqual(self.sql("SELECT count(*) FROM domainlist WHERE type = 0 AND"
                                      " domain = 'trk.allowlist-probe.test'").stdout.strip(), "0")


if __name__ == "__main__":
    unittest.main()
