"""Tests for scripts/pihole-adlists.sh and the blocklist file it reads.

Run: python3 -m unittest discover -s scripts/tests -v
The real round trip needs Docker (plain, or `sudo -n docker`) and the pinned Pi-hole image; it
starts a throwaway container, adlists-probe, and points the script at a local file:// list, so it
never downloads anything. Without Docker or the image it is skipped.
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
SCRIPT = ROOT / "scripts" / "pihole-adlists.sh"
LISTS = ROOT / "config" / "pihole" / "adlists.txt"
COMPOSE = ROOT / "docker-compose.yml"
HAGEZI_NORMAL = "https://cdn.jsdelivr.net/gh/hagezi/dns-blocklists@latest/adblock/multi.txt"

# Stands in for docker. gravity.db's adlist table is a text file of "address|status|number"
# lines; FAKE_GRAVITY_STATUS is the status `pihole -g` leaves on the new lists.
FAKE_DOCKER = r"""#!/usr/bin/env bash
db="$FAKE_DB"
case "$1" in
  info) exit 0 ;;
  inspect) [[ "$FAKE_RUNNING" == yes ]] && echo true || { echo "Error: No such object" >&2; exit 1; } ;;
  exec)
    shift 2
    printf '%s\n' "$*" >> "$FAKE_LOG"
    if [[ "$1" == pihole && "$2" == -g ]]; then
      [[ "${FAKE_GRAVITY_RC:-0}" == 0 ]] || { echo "gravity broke"; exit "$FAKE_GRAVITY_RC"; }
      tmp=$(mktemp)
      while IFS='|' read -r a s n; do
        [[ "$s" == new ]] && { s=${FAKE_GRAVITY_STATUS:-1}; n=500; }
        echo "$a|$s|$n"
      done < "$db" > "$tmp"; mv "$tmp" "$db"; exit 0
    fi
    q="$4"
    case "$q" in
      "SELECT address FROM adlist") cut -d'|' -f1 "$db" ;;
      INSERT*) a=$(sed -E "s/.*VALUES \('([^']*)'.*/\1/" <<<"$q"); echo "$a|new|0" >> "$db" ;;
      SELECT\ status*) a=$(sed -E "s/.*address = '([^']*)'.*/\1/" <<<"$q")
        grep -F "$a|" "$db" | head -1 | awk -F'|' '{print $2" "$3}' ;;
      *) exit 1 ;;
    esac ;;
  *) exit 1 ;;
esac
"""


def write_exe(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


class ListFileTest(unittest.TestCase):
    def test_hagezi_normal_is_listed(self) -> None:
        addrs = [ln.split()[0] for ln in LISTS.read_text().splitlines()
                 if ln.strip() and not ln.lstrip().startswith("#")]
        self.assertIn(HAGEZI_NORMAL, addrs)
        self.assertEqual(len(addrs), len(set(addrs)), "a list appears twice")


class FakeDockerTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        (tmp / "bin").mkdir()
        write_exe(tmp / "bin" / "docker", FAKE_DOCKER)
        self.db = tmp / "adlist.txt"
        self.db.write_text("https://raw.githubusercontent.com/StevenBlack/hosts/master/hosts|2|80000\n")
        self.log = tmp / "docker.log"
        self.log.write_text("")
        self.lists = tmp / "adlists.txt"
        self.env = {**os.environ, "PATH": f"{tmp / 'bin'}:{os.environ['PATH']}",
                    "FAKE_DB": str(self.db), "FAKE_LOG": str(self.log), "FAKE_RUNNING": "yes",
                    "PIHOLE_ADLISTS_FILE": str(self.lists)}

    def run_script(self, *args: str, **env: str) -> subprocess.CompletedProcess:
        return subprocess.run(["bash", str(SCRIPT), *args], env={**self.env, **env},
                              capture_output=True, text=True, timeout=60)

    def gravity_runs(self) -> int:
        return self.log.read_text().count("pihole -g")

    def test_adds_the_missing_list_and_rebuilds_gravity_once(self) -> None:
        self.lists.write_text(f"# note\n\n{HAGEZI_NORMAL}  HaGeZi Multi NORMAL\n")
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"{HAGEZI_NORMAL}|1|500", self.db.read_text())
        self.assertIn("HaGeZi Multi NORMAL (config/pihole/adlists.txt)", self.log.read_text())
        self.assertEqual(self.gravity_runs(), 1)
        self.assertEqual(r.stdout.strip().splitlines()[-1],
                         "Pi-hole blocklists: added HaGeZi Multi NORMAL (500 domains)")

    def test_second_run_changes_nothing(self) -> None:
        self.lists.write_text(f"{HAGEZI_NORMAL}  HaGeZi Multi NORMAL\n")
        self.run_script()
        before = self.db.read_text()
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.db.read_text(), before)
        self.assertEqual(self.gravity_runs(), 1)
        self.assertIn("all 1 from adlists.txt are already there", r.stdout)

    def test_list_already_there_but_switched_off_is_left_alone(self) -> None:
        # the fake keeps no "enabled" column: what matters is that nothing is written at all
        self.db.write_text(f"{HAGEZI_NORMAL}|2|500\n")
        self.lists.write_text(f"{HAGEZI_NORMAL}\n")
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("INSERT", self.log.read_text())
        self.assertEqual(self.gravity_runs(), 0)

    def test_failed_download_is_reported(self) -> None:
        self.lists.write_text(f"{HAGEZI_NORMAL}  HaGeZi Multi NORMAL\n")
        r = self.run_script(FAKE_GRAVITY_STATUS="4")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("didn't download: HaGeZi Multi NORMAL", r.stdout)

    def test_gravity_failure_is_reported(self) -> None:
        self.lists.write_text(f"{HAGEZI_NORMAL}\n")
        r = self.run_script(FAKE_GRAVITY_RC="3")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("rebuilding gravity failed (exit 3)", r.stdout)

    def test_check_mode_reads_the_real_file(self) -> None:
        r = self.run_script("--check", PIHOLE_ADLISTS_FILE=str(LISTS))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"missing: {HAGEZI_NORMAL}", r.stdout)

    def test_check_changes_nothing(self) -> None:
        self.lists.write_text(f"{HAGEZI_NORMAL}\n")
        r = self.run_script("--check")
        self.assertEqual(r.returncode, 0)
        self.assertIn("1 of 1 missing", r.stdout)
        self.assertNotIn("INSERT", self.log.read_text())

    def test_pihole_not_running_changes_nothing(self) -> None:
        self.lists.write_text(f"{HAGEZI_NORMAL}\n")
        r = self.run_script(FAKE_RUNNING="no")
        self.assertEqual(r.returncode, 2)
        self.assertIn("isn't running, nothing changed", r.stdout)
        self.assertEqual(self.log.read_text(), "")

    def test_refuses_addresses_that_could_break_the_sql(self) -> None:
        for bad in ["https://x.example/a'b.txt", "http://x.example/plain-http.txt",
                    "ftp://x.example/l.txt", "https://x.example/ok.txt it's"]:
            with self.subTest(bad=bad):
                self.lists.write_text(bad + "\n")
                r = self.run_script()
                self.assertEqual(r.returncode, 2, r.stdout)
                self.assertIn("line 1 of adlists.txt", r.stdout)
                self.assertEqual(self.log.read_text(), "")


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
    """The real gravity.db and `pihole -g`, with a file:// list so nothing is downloaded."""
    NAME = "adlists-probe"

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
        # wait for the image's own health check: its start-up creates gravity.db first, and a
        # query before that would create an empty gravity.db that start-up then trusts
        deadline = time.time() + 120
        while time.time() < deadline:
            h = subprocess.run([*cls.docker, "inspect", "-f", "{{.State.Health.Status}}", cls.NAME],
                               capture_output=True, text=True)
            if h.stdout.strip() == "healthy" and cls.sql("SELECT count(*) FROM adlist").returncode == 0:
                break
            time.sleep(2)
        else:
            raise unittest.SkipTest("Pi-hole didn't come up")
        cls.exec("sh", "-c", "printf '||ads.adlists-probe.test^\\n||trk.adlists-probe.test^\\n'"
                 " > /etc/pihole/probe-list.txt && chmod 644 /etc/pihole/probe-list.txt")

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

    def run_script(self, lists: Path) -> subprocess.CompletedProcess:
        env = {**os.environ, "PIHOLE_CONTAINER": self.NAME, "PIHOLE_ADLISTS_FILE": str(lists)}
        return subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True,
                              timeout=600)

    def test_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            lists = Path(d) / "adlists.txt"
            lists.write_text("file:///etc/pihole/probe-list.txt  Probe list\n")
            r = self.run_script(lists)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual(r.stdout.strip().splitlines()[-1],
                             "Pi-hole blocklists: added Probe list (2 domains)")
            row = self.sql("SELECT a.enabled, a.number, g.group_id FROM adlist a JOIN adlist_by_group g"
                           " ON g.adlist_id = a.id WHERE a.address = 'file:///etc/pihole/probe-list.txt'")
            self.assertEqual(row.stdout.strip(), "1|2|0")   # on, 2 domains, Default group
            hit = self.sql("SELECT count(*) FROM gravity WHERE domain = '||ads.adlists-probe.test^'")   # adblock entries are kept as written
            self.assertEqual(hit.stdout.strip(), "1")
            # and Pi-hole really blocks it (blocking mode NULL answers 0.0.0.0)
            dig = self.exec("dig", "+short", "+time=3", "@127.0.0.1", "trk.adlists-probe.test")
            self.assertEqual(dig.stdout.strip(), "0.0.0.0", dig.stdout + dig.stderr)
            # the default StevenBlack list is still there
            self.assertIn("StevenBlack", self.sql("SELECT address FROM adlist").stdout)

            # switched off in the admin page: the next run leaves it off and doesn't rebuild
            self.sql("UPDATE adlist SET enabled = 0 WHERE address = 'file:///etc/pihole/probe-list.txt'")
            updated = self.sql("SELECT value FROM info WHERE property = 'updated'").stdout
            r = self.run_script(lists)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("already there", r.stdout)
            self.assertEqual(self.sql("SELECT enabled FROM adlist WHERE address ="
                                      " 'file:///etc/pihole/probe-list.txt'").stdout.strip(), "0")
            self.assertEqual(self.sql("SELECT value FROM info WHERE property = 'updated'").stdout,
                             updated)


if __name__ == "__main__":
    unittest.main()
