"""ssh_diagnose: Hermes's one read-only check tool (it took over system_check, storage_diagnose and ssh_read_log).
Run from hermes/ssh-mcp:  python -m unittest discover -s tests"""
import asyncio
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import server  # noqa: E402
from test_playbook import _template  # noqa: E402


def run(**kw):
    with patch.object(server, "run_on", AsyncMock(return_value="ran")) as ro, \
            patch.object(server, "_py_on", AsyncMock(return_value="py")) as py:
        out = asyncio.run(server.ssh_diagnose(**kw))
    return out, ro, py


# A docker that knows one container, started at 21:30 UTC on 1 July 2027 (00:30 on 2 July in Germany)
FAKE_DOCKER = '''#!/bin/bash
case "$*" in
  "ps -a"*) echo sonarr ;;
  *"{{.State.StartedAt}}"*"{{"*) echo "BAD: the raw time is still in the format: $*" ;;
  *"{{.State.StartedAt}}"*) echo 2027-07-01T21:30:00.123456789Z ;;
  "inspect --format "*) echo "$3" ;;
esac
'''


class LocalTimes(unittest.TestCase):
    def sh(self, cmd):
        with tempfile.TemporaryDirectory() as d:
            exe = os.path.join(d, "docker")
            with open(exe, "w", encoding="utf-8") as f:
                f.write(FAKE_DOCKER)
            os.chmod(exe, 0o755)
            env = {**os.environ, "PATH": f"{d}:{os.environ['PATH']}", "TZ": "Etc/UTC"}
            return subprocess.run(["bash", "-c", cmd], env=env, capture_output=True, text=True, timeout=20).stdout

    def test_a_containers_start_is_on_the_pis_clock(self):
        for cmd in (server.CHECKS["container_health"], server.CHECKS["container_inspect"].replace("{container}", "sonarr"),
                    server.STACK_CHECKS["images"], server.NET_CHECKS["tunnel"].split("curl")[0] + "true"):
            out = self.sh(cmd)
            self.assertIn("2027-07-02 00:30", out)
            self.assertNotIn("BAD", out)
            self.assertNotIn("21:30", out)

    def test_restart_says_when_it_started(self):
        sent = []

        async def run_on(host, cmd, timeout=0):
            sent.append(cmd)
            return "[exit 0]"
        with patch.object(server, "run_on", run_on):
            asyncio.run(server.restart_container("pi", "sonarr"))
        self.assertIn("started 2027-07-02 00:30:00", self.sh(sent[-1]))


class DiagnoseTests(unittest.TestCase):
    def test_plain_check_runs_its_command(self):
        out, ro, py = run(check="memory")
        self.assertEqual(out, "ran")
        self.assertEqual(ro.call_args.args[:2], ("pi", server.CHECKS["memory"]))
        py.assert_not_called()

    def test_system_checks_run_the_pi_script(self):
        for c in server.SYSTEM_CHECKS:
            out, ro, py = run(check=c)
            self.assertEqual(out, "py", c)
            self.assertEqual(py.call_args.args[:3], ("pi", server._SYSCHECK_PY, [c]))
            ro.assert_not_called()

    def test_storage_checks(self):
        out, ro, _ = run(check="mergerfs")
        self.assertEqual(ro.call_args.args[1], server.STORAGE_CHECKS["mergerfs"])
        out, ro, _ = run(check="space_hogs", path="/storage/shows")
        self.assertIn("du -xh --max-depth=1 /storage/shows ", ro.call_args.args[1])
        for bad in ("", "/etc", "/storage/../etc", "/storage/x;reboot"):
            out, ro, _ = run(check="space_hogs", path=bad)
            self.assertTrue(out.startswith("ERROR"), bad)
            ro.assert_not_called()

    def test_log_file(self):
        out, ro, _ = run(check="log_file", path="/var/log/syslog")
        self.assertEqual(ro.call_args.args[1], "tail -n 100 /var/log/syslog")
        for bad in ("", "/etc/shadow", "/var/log/../../etc/shadow"):
            out, ro, _ = run(check="log_file", path=bad)
            self.assertTrue(out.startswith("ERROR"), bad)
            ro.assert_not_called()

    def test_service_and_container_still_validated(self):
        out, ro, _ = run(check="service_logs", service="gsbot; reboot")
        self.assertTrue(out.startswith("ERROR"))
        out, ro, _ = run(check="container_logs", container="")
        self.assertTrue(out.startswith("ERROR"))
        out, ro, _ = run(check="container_logs", container="sonarr")
        self.assertEqual(ro.call_args.args[1], "docker logs --tail 80 sonarr 2>&1")

    def test_old_names_still_work_but_are_not_offered(self):
        for c in server._OLD_CHECKS:
            out, _, _ = run(check=c, container="plex")
            self.assertFalse(out.startswith("ERROR"), c)
        out, ro, py = run(check="nope")
        self.assertTrue(out.startswith("ERROR"))
        ro.assert_not_called()
        py.assert_not_called()
        offered = out.split("Use one of: ", 1)[1].split(", ")
        self.assertEqual(set(offered) & server._OLD_CHECKS, set())
        for c in list(server.SYSTEM_CHECKS) + ["mergerfs", "missing_drive", "log_file", "ssh_access"]:
            self.assertIn(c, offered)

    def test_every_offered_check_is_in_the_docstring(self):
        doc = server.ssh_diagnose.__doc__
        for c in server._diagnose_checks():
            self.assertIn(c, doc, c)

    def test_hermes_has_one_check_tool(self):
        _, bound = _template()
        self.assertIn("ssh_diagnose", bound)
        for gone in ("system_check", "storage_diagnose", "ssh_read_log"):
            self.assertNotIn(gone, bound)


if __name__ == "__main__":
    unittest.main()
