"""Regression tests for the roles-installer review fixes shipped on main.

Covers, against the real install.sh + scripts/roles.sh with a Docker double:
  - an existing .env without PI_ROLES (a pre-roles install) no longer aborts the
    installer, and its running/recorded profiles seed the old model
  - legacy containers running from before roles existed are removed on the first
    role change
  - downloader→vpn removes only the downloader services (dependency-complete
    old model: gluetun stays out of the removal list because vpn remains)
  - a compose model that cannot be resolved aborts before .env is rewritten
  - fresh installs and .env files without COMPOSE_PROFILES are supported

Run: python3 -m unittest discover -s scripts/tests -v
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BASH = os.environ.get("ROLE_TEST_BASH", "bash")

DOCKER = r"""#!/usr/bin/env bash
docker() {
  printf '%s | %s\n' "${COMPOSE_PROFILES:-}" "$*" >> "$CALL_LOG"
  if [[ "$1" == ps ]]; then
    # simulate running containers when MOCK_RUNNING is set
    [[ -z "$MOCK_RUNNING" ]] && return 1
    # docker ps -q: return something so running_profiles thinks daemon is reachable
    [[ "$2" == "-q" ]] && { echo "fakeid"; return 0; }
    # docker ps --filter ... --format: emit service names from MOCK_RUNNING
    for name in ${MOCK_RUNNING//,/ }; do echo "$name"; done
    return 0
  fi
  if [[ "$1" == inspect ]]; then
    [[ ",$MOCK_RUNNING," == *",${@: -1},"* ]] && echo running; return
  fi
  if [[ "$1 $2" == "compose config" ]]; then
    # --format json: return a minimal model (used by running_profiles)
    if [[ "$*" == *"--format json"* ]]; then
      python3 -c "
import json, sys, os
mock = os.environ.get('MOCK_RUNNING','')
names = [n for n in mock.split(',') if n]
svcs = {}
profiles_map = {
  'plex':'media','jellyfin':'media','kometa':'media',
  'qbittorrent':'downloader','sonarr':'downloader','radarr':'downloader',
  'bazarr':'downloader','jackett':'downloader','flaresolverr':'downloader',
  'gluetun':'vpn','pihole':'dns','cloudflared':'remote','kagent-db':'hermes',
  'grafana':'monitoring','victoria-metrics':'monitoring',
}
for n in names:
  p = profiles_map.get(n)
  svcs[n] = {'profiles': [p] if p else []}
# also add every possible service so all_model works
for svc, prof in profiles_map.items():
  if svc not in svcs:
    svcs[svc] = {'profiles': [prof]}
print(json.dumps({'name':'homelab-as-code','services':svcs}))
"
      return 0
    fi
    [[ "$FAIL_CONFIG" == no ]] || { echo "service \"flaresolverr\" depends on undefined service \"gluetun\"" >&2; return 42; }
    local profiles=",${COMPOSE_PROFILES:-},"
    if [[ "$profiles" == *,downloader,* && "$profiles" != *,vpn,* ]]; then
      echo "service \"flaresolverr\" depends on undefined service \"gluetun\"" >&2; return 42
    fi
    [[ "$profiles" != *,media,* ]] || printf 'plex\njellyfin\nkometa\n'
    [[ "$profiles" != *,downloader,* ]] || printf 'qbittorrent\nsonarr\nradarr\nbazarr\njackett\nflaresolverr\n'
    [[ "$profiles" != *,vpn,* ]] || echo gluetun
    [[ "$profiles" != *,dns,* ]] || echo pihole
    [[ "$profiles" != *,remote,* ]] || echo cloudflared
    [[ "$profiles" != *,hermes,* ]] || echo kagent-db
    [[ "$profiles" != *,monitoring,* ]] || printf 'grafana\nvictoria-metrics\n'
    return 0
  fi
  return 0
}
docker "$@"
"""


class RoleTransitionTests(unittest.TestCase):
    def setUp(self):
        if os.name != "nt" and os.geteuid() == 0:
            self.skipTest("the installer intentionally refuses root")
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "scripts").mkdir()
        (self.root / "qbittorrent").mkdir()
        (self.root / "qbittorrent" / "vpn.env").write_text("# placeholder\n")
        shutil.copy(ROOT / "install.sh", self.root / "install.sh")
        shutil.copy(ROOT / "scripts" / "roles.sh", self.root / "scripts" / "roles.sh")
        (self.root / "bin").mkdir()
        fake = self.root / "bin" / "docker"
        fake.write_text(DOCKER, encoding="utf-8", newline="\n")
        fake.chmod(0o755)
        self.envfile = self.root / ".env"
        self.calls = self.root / "calls.log"

    def install(self, roles, running="", fail_config=False):
        env = dict(os.environ, CALL_LOG=self.calls.as_posix(),
                   MOCK_RUNNING=running, FAIL_CONFIG="yes" if fail_config else "no")
        env["PATH"] = str(self.root / "bin") + os.pathsep + env["PATH"]
        env.pop("COMPOSE_PROFILES", None)   # never leak the developer's selection in
        return subprocess.run([BASH, (self.root / "install.sh").as_posix(),
                                "--roles", roles, "--remote", "no", "--yes"],
                               env=env, capture_output=True, text=True, encoding="utf-8")

    def removed(self):
        return [line.split("compose rm -sf ", 1)[1].split()
                for line in self.calls.read_text().splitlines()
                if "compose rm -sf " in line]

    def test_env_without_pi_roles_does_not_abort(self):
        self.envfile.write_text("COMPOSE_PROFILES=remote\nOTHER=keep\n")
        result = self.install("dns")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("OTHER=keep", self.envfile.read_text())
        self.assertIn("PI_ROLES=dns", self.envfile.read_text())
        self.assertEqual(set(self.removed()[0]), {"cloudflared"})

    def test_legacy_running_containers_removed_on_first_role_change(self):
        result = self.install("dns", running="plex,qbittorrent,gluetun,pihole")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(set(self.removed()[0]), {
            "plex", "jellyfin", "kometa", "qbittorrent", "sonarr", "radarr",
            "bazarr", "jackett", "flaresolverr", "gluetun",
        })
        self.assertIn("COMPOSE_PROFILES=dns", self.envfile.read_text())

    def test_downloader_to_vpn_removes_only_downloaders(self):
        self.envfile.write_text("PI_ROLES=downloader,vpn\nCOMPOSE_PROFILES=downloader,vpn\n")
        result = self.install("vpn")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(set(self.removed()[0]), {
            "qbittorrent", "sonarr", "radarr", "bazarr", "jackett", "flaresolverr",
        })
        self.assertIn("downloader,vpn | compose config", self.calls.read_text())
        self.assertIn("COMPOSE_PROFILES=vpn", self.envfile.read_text())

    def test_unresolvable_compose_model_preserves_previous_selection(self):
        before = "PI_ROLES=downloader,vpn\nCOMPOSE_PROFILES=downloader,vpn\n"
        self.envfile.write_text(before)
        result = self.install("dns", fail_config=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.envfile.read_text(), before)
        self.assertEqual(self.removed(), [])
        self.assertNotIn("compose up", self.calls.read_text())

    def test_fresh_install_and_env_without_profiles(self):
        for contents in (None, "OTHER=keep\n"):
            with self.subTest(contents=contents):
                if contents is None:
                    self.envfile.unlink(missing_ok=True)
                else:
                    self.envfile.write_text(contents)
                result = self.install("dns")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("COMPOSE_PROFILES=dns", self.envfile.read_text())


if __name__ == "__main__":
    unittest.main()
