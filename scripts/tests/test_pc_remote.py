"""Tests for scripts/pc_remote.py, the handheld remote's job service: wake packets, the token and
home-network gates, the fixed job list, one run at a time, and the hosts file it shares with /pc.

Run: python3 -m unittest discover -s scripts/tests -v
"""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import pc_remote  # noqa: E402
from ci_ports import local_server  # noqa: E402

TOKEN = "t" * 32


class WakeOnLanTest(unittest.TestCase):
    def test_magic_packet(self) -> None:
        pkt = pc_remote.magic_packet("AA:bb:CC:00:11:22")
        self.assertEqual(len(pkt), 102)
        self.assertEqual(pkt[:6], b"\xff" * 6)
        self.assertEqual(pkt[6:12], bytes.fromhex("aabbcc001122"))
        self.assertEqual(pkt[6:], bytes.fromhex("aabbcc001122") * 16)

    def test_mac_formats(self) -> None:
        for good in ("aa-bb-cc-00-11-22", "aabbcc001122", "AA:BB:CC:00:11:22"):
            self.assertEqual(len(pc_remote.parse_mac(good)), 6)
        for bad in ("aa:bb:cc:00:11", "aa:bb-cc:00:11:22", "zz:bb:cc:00:11:22", "aa:bb:cc:00:11:22; rm"):
            with self.assertRaises(ValueError):
                pc_remote.parse_mac(bad)

    def test_wol_file(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "pc_wol"
            self.assertIsNone(pc_remote.read_wol(f))
            f.write_text("aa:bb:cc:00:11:22 192.168.1.255\n")
            self.assertEqual(pc_remote.read_wol(f), ("aa:bb:cc:00:11:22", "192.168.1.255"))
            f.write_text("aa:bb:cc:00:11:22\n")
            self.assertEqual(pc_remote.read_wol(f), ("aa:bb:cc:00:11:22", "255.255.255.255"))
            f.write_text("aa:bb:cc:00:11:22 not-an-ip\n")
            with self.assertRaises(ValueError):
                pc_remote.read_wol(f)


class HostsTest(unittest.TestCase):
    def test_reads_the_pc_hosts_format(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "pc_hosts"
            f.write_text("windows 192.168.1.2 2222 owner\nlinux 192.168.1.2 22 owner\nmac 1 2 3\nbad line\n")
            self.assertEqual(pc_remote.read_hosts(f), {"windows": ("192.168.1.2", 2222, "owner"),
                                                       "linux": ("192.168.1.2", 22, "owner")})
            self.assertEqual(pc_remote.read_hosts(Path(d) / "missing"), {})

    def test_off_when_nothing_answers(self) -> None:
        self.assertEqual(pc_remote.current_os({}), "off")


class GateTest(unittest.TestCase):
    def test_home_network_only(self) -> None:
        for ok in ("192.168.1.40", "192.168.1.5", "127.0.0.1", "::1", "::ffff:10.0.0.3"):
            self.assertTrue(pc_remote.client_allowed(ok), ok)
        for bad in ("8.8.8.8", "1.1.1.1", "::ffff:8.8.8.8", "nonsense"):
            self.assertFalse(pc_remote.client_allowed(bad), bad)

    def test_token(self) -> None:
        self.assertTrue(pc_remote.token_ok(TOKEN, TOKEN))
        self.assertFalse(pc_remote.token_ok(None, TOKEN))
        self.assertFalse(pc_remote.token_ok("wrong", TOKEN))
        self.assertFalse(pc_remote.token_ok("", ""))

    def test_only_listed_jobs_and_risky_ones_need_confirm(self) -> None:
        self.assertEqual(pc_remote.check_run_request({"job": "status"}), "status")
        self.assertEqual(pc_remote.check_run_request({"job": "shutdown", "confirm": True}), "shutdown")
        for body in ({"job": "shutdown"}, {"job": "shutdown", "confirm": "yes"}, {"job": "rm -rf /"},
                     {"job": ["status"]}, {}):
            with self.assertRaises(ValueError):
                pc_remote.check_run_request(body)
        for job in ("shutdown", "restart", "other-os", "updates", "sleep"):
            self.assertTrue(pc_remote.JOBS[job][1], f"{job} should need confirm")

    def test_every_ansible_job_has_a_playbook(self) -> None:
        book = pc_remote.ANSIBLE_DIR
        for name in ("status", "sleep", "lock", "updates", "apollo", "wsl"):
            self.assertTrue((book / f"{name}.yml").is_file(), name)

    def test_wsl_jobs_need_windows(self) -> None:
        orig = pc_remote.current_os
        try:
            pc_remote.current_os = lambda hosts=None: "linux"
            for job in ("wsl-status", "wsl-restart", "wsl-stop"):
                with self.assertRaises(pc_remote.JobError, msg=job):
                    pc_remote.run_job(job, [])
        finally:
            pc_remote.current_os = orig

    def test_wsl_jobs_pass_their_action_to_the_playbook(self) -> None:
        # not as "action": that's one of Ansible's reserved names (a warning on every run)
        calls = []
        with mock.patch.object(pc_remote, "current_os", lambda hosts=None: "windows"), \
                mock.patch.object(pc_remote, "playbook", lambda *a, **kw: calls.append((a, kw)) or "ok"):
            for job in ("wsl-status", "wsl-restart", "wsl-stop"):
                pc_remote.run_job(job, [])
        self.assertEqual([(a[0], kw["extra"]) for a, kw in calls],
                         [("wsl", {"pc_remote_wsl": "status"}), ("wsl", {"pc_remote_wsl": "restart"}),
                          ("wsl", {"pc_remote_wsl": "stop"})])
        book = (pc_remote.ANSIBLE_DIR / "wsl.yml").read_text()
        self.assertIn("pc_remote_wsl | default('status')", book)
        self.assertNotIn("--exec", book)   # a wsl.exe that ends at once lets WSL stop again
        self.assertIn("Start-ScheduledTask -TaskName 'Hermes WSL'", book)

    def test_wsl_jobs_need_confirm_or_not(self) -> None:
        self.assertFalse(pc_remote.JOBS["wsl-status"][1])
        self.assertTrue(pc_remote.JOBS["wsl-restart"][1])
        self.assertTrue(pc_remote.JOBS["wsl-stop"][1])


class ServerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.release = threading.Event()
        self.sent: list[str] = []

        def runner(job: str, log: list[str]) -> str:
            log.append(f"running {job}")
            self.release.wait(5)
            if job == "lock":
                raise pc_remote.JobError("nobody to lock")
            return f"{job} done"

        self.runs = pc_remote.Runs(runner=runner, notify=self.sent.append)
        self.httpd = local_server(ThreadingHTTPServer,
                                  pc_remote.make_handler(TOKEN, self.runs, state=lambda: "windows"))
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def tearDown(self) -> None:
        self.release.set()
        self.httpd.shutdown()
        self.httpd.server_close()

    def call(self, path: str, body: dict | None = None, token: str | None = TOKEN) -> tuple[int, object]:
        headers = {"Content-Type": "application/json"}
        if token is not None:
            headers["X-Token"] = token
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                raw = r.read().decode()
                return r.status, (json.loads(raw) if r.headers.get_content_type() == "application/json" else raw)
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode() or "null")

    def wait_done(self, rid: str) -> dict:
        for _ in range(100):
            code, run = self.call(f"/api/runs/{rid}")
            if run["state"] != "running":
                return run
            time.sleep(0.05)
        self.fail("run never finished")

    def test_needs_the_token(self) -> None:
        self.assertEqual(self.call("/api/state", token=None)[0], 401)
        self.assertEqual(self.call("/api/state", token="nope")[0], 401)
        self.assertEqual(self.call("/api/run", {"job": "status"}, token=None)[0], 401)
        self.assertEqual(self.call("/health", token=None), (200, "ok"))
        code, page = self.call("/", token=None)
        self.assertEqual(code, 200)
        self.assertIn("X-Token", page)
        self.assertNotIn(TOKEN, page)

    def test_state_and_jobs(self) -> None:
        self.assertEqual(self.call("/api/state"), (200, {"pc": pc_remote.PC_NAME, "os": "windows", "busy": None}))
        code, jobs = self.call("/api/jobs")
        self.assertEqual([j["id"] for j in jobs], list(pc_remote.JOBS))

    def test_run_one_at_a_time_and_notify(self) -> None:
        code, r = self.call("/api/run", {"job": "status"})
        self.assertEqual(code, 202)
        self.assertEqual(self.call("/api/run", {"job": "wake"})[0], 409)   # busy
        self.release.set()
        run = self.wait_done(r["id"])
        self.assertEqual((run["state"], run["message"], run["log"]), ("ok", "status done", ["running status"]))
        for _ in range(100):   # the Telegram post goes out just after the run is marked done
            if self.sent:
                break
            time.sleep(0.05)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("Status", self.sent[0])

    def test_failed_run_and_bad_requests(self) -> None:
        self.release.set()
        code, r = self.call("/api/run", {"job": "lock"})
        run = self.wait_done(r["id"])
        self.assertEqual((run["state"], run["message"]), ("failed", "nobody to lock"))
        self.assertEqual(self.call("/api/run", {"job": "shutdown"})[0], 400)
        self.assertEqual(self.call("/api/run", {"job": "whoami"})[0], 400)
        self.assertEqual(self.call("/api/runs/nope")[0], 404)


class JobLogicTest(unittest.TestCase):
    def test_power_jobs_go_to_the_running_os(self) -> None:
        calls = []
        orig = (pc_remote.current_os, pc_remote.power)
        try:
            pc_remote.power = lambda os_name, cmd, hosts=None: calls.append((os_name, cmd)) or "ok"
            pc_remote.current_os = lambda hosts=None: "windows"
            pc_remote.run_job("other-os", [])
            pc_remote.run_job("shutdown", [])
            pc_remote.current_os = lambda hosts=None: "linux"
            pc_remote.run_job("other-os", [])
            pc_remote.run_job("restart", [])
            pc_remote.current_os = lambda hosts=None: "off"
            with self.assertRaises(pc_remote.JobError):
                pc_remote.run_job("shutdown", [])
        finally:
            pc_remote.current_os, pc_remote.power = orig
        self.assertEqual(calls, [("windows", "reboot-linux"), ("windows", "shutdown"),
                                 ("linux", "reboot-windows"), ("linux", "reboot")])

    def test_wake_when_already_on_sends_nothing(self) -> None:
        orig = (pc_remote.current_os, pc_remote.send_wol)
        sent = []
        try:
            pc_remote.current_os = lambda hosts=None: "linux"
            pc_remote.send_wol = lambda *a: sent.append(a)
            self.assertIn("already on", pc_remote.job_wake([]))
        finally:
            pc_remote.current_os, pc_remote.send_wol = orig
        self.assertEqual(sent, [])


if __name__ == "__main__":
    unittest.main()
