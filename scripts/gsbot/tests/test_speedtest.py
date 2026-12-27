"""speedtest.py: curl output parsing, the result text, and the device test page's server."""
import http.client
import json
import os
import shutil
import socket
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import speedtest

SAMPLE = """meta {"clientIp":"203.0.113.5","asOrganization":"Example ISP","city":"Frankfurt","country":"DE"}
ping 0.004 0.014
ping 0.001 0.010
ping 0.001 0.012
down 100000000 8.0
down 100000000 8.0
down 50000000 8.0
up 6000000 8.0
up 6000000 8.0
"""


class Script(unittest.TestCase):
    def test_parses_in_posix_shells(self):
        checked = 0
        for sh in ("sh", "dash", "bash", "busybox"):
            path = shutil.which(sh)
            if not path:
                continue
            checked += 1
            argv = [path, "sh", "-n"] if sh == "busybox" else [path, "-n"]
            p = subprocess.run(argv, input=speedtest.script(), capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, f"{sh}: {p.stderr}")
        self.assertGreater(checked, 0, "no POSIX shell found to check the script with")

    def test_numbers_only(self):
        s = speedtest.script(streams=3, seconds=5, up_mb=2)
        self.assertIn("-lt 3", s)
        self.assertIn("--max-time 5", s)
        self.assertIn("head -c 2000000", s)
        self.assertIn("https://speed.cloudflare.com", s)

    def test_download_volume_is_capped_per_path(self):
        import re
        for n in (1, 4, 8):
            sizes = [int(x) for x in re.findall(r"bytes=(\d+)", speedtest.script(streams=n))]
            each = max(sizes)   # the ping probe asks for bytes=0; the download is the other one
            self.assertGreater(each, 0)
            self.assertEqual(each, speedtest.DOWN_TOTAL // n)
            self.assertLessEqual(each * n, speedtest.DOWN_TOTAL)

    def test_runs_with_a_fake_curl(self):
        """The script really prints one line per connection, which parse() reads back."""
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        fake = os.path.join(d, "curl")
        with open(fake, "w") as fh:
            fh.write('#!/bin/sh\n'
                     'for a in "$@"; do case "$a" in\n'
                     '  */meta) echo \'{"clientIp":"1.2.3.4"}\'; exit 0;;\n'
                     '  *bytes=0) echo "ping 0.001 0.011"; exit 0;;\n'
                     '  *__down*) echo "down 10000000 1.0"; exit 0;;\n'
                     '  *__up) cat >/dev/null; echo "up 5000000 1.0"; exit 0;;\n'
                     'esac; done\n')
        os.chmod(fake, 0o755)
        env = dict(os.environ, PATH=d + os.pathsep + os.environ.get("PATH", ""))
        p = subprocess.run(["sh", "-c", speedtest.script(streams=2, seconds=3, up_mb=1)],
                           capture_output=True, text=True, env=env, timeout=30)
        r = speedtest.parse(p.stdout)
        self.assertEqual(r["meta"], {"clientIp": "1.2.3.4"})
        self.assertEqual(r["ping_ms"], 10)
        self.assertEqual(r["down"], 160.0)   # 2 × 80 Mbit/s
        self.assertEqual(r["up"], 80.0)      # 2 × 40 Mbit/s


class Parse(unittest.TestCase):
    def test_sample(self):
        r = speedtest.parse(SAMPLE)
        self.assertEqual(r["meta"]["asOrganization"], "Example ISP")
        self.assertEqual(r["ping_ms"], 9)          # best connect time minus DNS
        self.assertEqual(r["down"], 250.0)         # 100+100+50 Mbit/s side by side
        self.assertEqual(r["up"], 12.0)

    def test_nothing(self):
        self.assertEqual(speedtest.parse(""), {"meta": None, "ping_ms": None, "down": None, "up": None})
        r = speedtest.parse("meta \ndown 0 0.0\nup x y\ngarbage")
        self.assertIsNone(r["down"])
        self.assertIsNone(r["up"])

    def test_direct_error_when_no_answer(self):
        with patch.object(speedtest.media_host, "run", return_value=(124, "[TIMEOUT]")):
            self.assertIn("timed out", speedtest.test_direct()["error"])
        with patch.object(speedtest.media_host, "run", return_value=(0, "nocurl\n")):
            self.assertIn("curl", speedtest.test_direct()["error"])


class VpnPath(unittest.TestCase):
    def test_uses_the_qbittorrent_container(self):
        calls = []

        def fake(argv, timeout):
            calls.append(argv)
            return 0, SAMPLE

        with patch.object(speedtest, "_run", side_effect=fake):
            r = speedtest.test_vpn()
        self.assertEqual(r["down"], 250.0)
        self.assertEqual(calls[0][:4], ["docker", "exec", speedtest.QBIT, "sh"])
        self.assertEqual(len(calls), 1)

    def test_falls_back_to_a_curl_container_on_gluetuns_network(self):
        outs = iter([(0, "nocurl\n"), (0, SAMPLE)])
        calls = []

        def fake(argv, timeout):
            calls.append(argv)
            return next(outs)

        with patch.object(speedtest, "_run", side_effect=fake):
            r = speedtest.test_vpn()
        self.assertEqual(r["up"], 12.0)
        self.assertIn("--network", calls[1])
        self.assertIn(f"container:{speedtest.VPN}", calls[1])
        self.assertIn("--rm", calls[1])

    def test_container_down(self):
        with patch.object(speedtest, "_run", return_value=(1, "Error: No such container: qbittorrent")):
            self.assertIn("isn't running", speedtest.test_vpn()["error"])


class Render(unittest.TestCase):
    def test_upload_advice_and_streams(self):
        direct = speedtest.parse(SAMPLE)
        vpn = dict(speedtest.parse(SAMPLE), meta={"clientIp": "198.51.100.7", "city": "Frankfurt"})
        with patch.object(speedtest, "UPLOAD_SETTING", 47.0):
            text = speedtest.render(direct, vpn, (20.0, 3.0), 0)
        self.assertIn("1 stream in 1080p", text)
        self.assertIn("STREAM_UPLOAD_MBPS=12", text)
        self.assertIn("qBittorrent was using", text)
        self.assertNotIn("home IP", text)

    def test_vpn_leak_warning(self):
        r = speedtest.parse(SAMPLE)
        text = speedtest.render(r, r, None, 0)
        self.assertIn("home IP", text)

    def test_errors_are_escaped(self):
        text = speedtest.render({"error": "<b>x</b>"}, {"error": "y"}, None, 0)
        self.assertIn("&lt;b&gt;", text)


class DeviceResults(unittest.TestCase):
    def test_clean(self):
        r = speedtest.clean_result(json.dumps({"ping": 4.2, "down": 300, "up": 120,
                                               "ua": "Mozilla/5.0 (iPhone; CPU iPhone OS)"}).encode(), "192.168.1.9")
        self.assertEqual(r["device"], "iPhone")
        self.assertEqual(r["down"], 300.0)
        self.assertIn("Enough for 4K", speedtest.device_text(r))

    def test_rejects(self):
        for raw in (b"not json", b"{}", json.dumps({"ping": "x", "down": 1, "up": 1}).encode(),
                    json.dumps({"ping": -1, "down": 1, "up": 1}).encode(),
                    json.dumps({"ping": 3, "down": 0, "up": 50}).encode(),
                    json.dumps({"ping": 3, "down": 50, "up": 0}).encode()):
            self.assertIsNone(speedtest.clean_result(raw, "1.2.3.4"))

    def test_slow_wifi_text(self):
        r = {"device": "Android", "ip": "192.168.1.3", "ping": 30.0, "down": 8.0, "up": 5.0}
        self.assertIn("usually Wi-Fi", speedtest.device_text(r))


class DeviceServer(unittest.TestCase):
    """The real server and handler, fed through a socket pair instead of a TCP connection.

    The Pi's CI runner can't connect to any address on the Pi itself, 127.0.0.1 included
    (install-pi-runner.sh's firewall rule), so these tests never open a network connection:
    each request goes to the server's own request handling over socket.socketpair(), the way
    serve_forever() hands it an accepted connection, with a home network address as the client.
    """
    CLIENT = ("192.168.1.20", 50000)

    def setUp(self):
        self.srv = speedtest.DeviceServer(port=0, bind="127.0.0.1")   # listens, but nothing connects
        self.srv.start()
        self.base = f"/{self.srv.token}/"

    def tearDown(self):
        self.srv.stop()

    def _connect(self):
        """A connection to the server, as if a device on the home network had opened it."""
        dev, pi = socket.socketpair()
        dev.settimeout(10)
        self.addCleanup(dev.close)
        self.srv.httpd.process_request(pi, self.CLIENT)   # handled in its own thread, like a real one
        return dev

    def _get(self, path, data=None, ctype=None):
        conn = http.client.HTTPConnection("pi")
        conn.sock = self._connect()
        conn.request("GET" if data is None else "POST", path, body=data,
                     headers={"Content-Type": ctype} if ctype else {})
        r = conn.getresponse()
        try:
            return r.status, r.read()
        finally:
            conn.close()

    def test_page_script_is_valid_javascript(self):
        """The page's script as served must parse, or the device test never starts."""
        import re
        node = shutil.which("node")
        if not node:
            self.skipTest("node isn't installed")
        _, body = self._get(self.base)
        js = re.search(r"<script>(.*)</script>", body.decode(), re.S).group(1)
        self.assertIn("replace(/\\/?$/,'/')", js)   # the path regex reaches the browser as /\/?$/
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        path = os.path.join(d, "page.js")
        with open(path, "w") as fh:
            fh.write(js)
        p = subprocess.run([node, "--check", path], capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)

    def test_page_ping_down_up_result(self):
        status, body = self._get(self.base)
        self.assertEqual(status, 200)
        self.assertIn(b"Speed between this device and the Pi", body)
        self.assertEqual(self._get(self.base + "ping")[1], b"ok")
        self.assertEqual(len(self._get(self.base + "down?mb=2")[1]), 2 << 20)
        status, body = self._get(self.base + "up", data=b"\0" * 300_000)
        self.assertEqual(json.loads(body)["bytes"], 300_000)
        status, _ = self._get(self.base + "result", ctype="application/json",
                              data=json.dumps({"ping": 3, "down": 500, "up": 200, "ua": "Windows"}).encode())
        self.assertEqual(status, 204)
        r = self.srv.results.get(timeout=2)
        self.assertEqual((r["device"], r["ip"], r["down"]), ("Windows PC", "192.168.1.20", 500.0))
        self.assertGreater(self.srv.hits, 0)

    def test_token_is_long_and_fresh(self):
        other = speedtest.DeviceServer(port=0, bind="127.0.0.1")
        self.addCleanup(other.httpd.server_close)
        self.assertGreaterEqual(len(self.srv.token), 12)
        self.assertNotEqual(self.srv.token, other.token)

    def test_wrong_token_and_bad_input(self):
        for path in ("/", "/nope/ping"):
            self.assertEqual(self._get(path)[0], 404)
        self.assertEqual(self._get(self.base + "result", data=b"{}", ctype="application/json")[0], 400)
        self.assertTrue(self.srv.results.empty())

    def test_down_stops_when_the_device_stops_reading(self):
        """A device that opens a download and never reads it doesn't hold a slot for long."""
        import time
        with patch.object(speedtest, "DOWN_LIMIT_S", 1):
            s = self._connect()
            s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
            s.sendall(f"GET /{self.srv.token}/down?mb=100 HTTP/1.1\r\nHost: x\r\n\r\n".encode())
            freed = False
            time.sleep(0.3)
            self.assertLess(self.srv.slots._value, speedtest.MAX_ACTIVE, "the download never started")
            for _ in range(40):
                time.sleep(0.2)
                if self.srv.slots._value == speedtest.MAX_ACTIVE:
                    freed = True
                    break
            self.assertTrue(freed, "the download kept its slot")

    def test_down_size_is_capped(self):
        conn = http.client.HTTPConnection("pi")
        conn.sock = self._connect()
        conn.request("GET", self.base + "down?mb=999999")
        r = conn.getresponse()
        self.addCleanup(conn.close)   # not read: only the announced size matters
        self.assertEqual(int(r.headers["Content-Length"]), speedtest.MAX_DOWN_MB << 20)

    def test_no_network_connection_is_needed(self):
        """Guards the point of this class: a request works with every network connect refused."""
        def refuse(*a, **k):
            raise AssertionError("the test opened a network connection")
        with patch.object(socket.socket, "connect", refuse), \
                patch.object(socket, "create_connection", refuse):
            self.assertEqual(self._get(self.base + "ping"), (200, b"ok"))


class DeviceChat(unittest.IsolatedAsyncioTestCase):
    async def test_results_go_to_the_chat_that_asked_last(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        srv = SimpleNamespace(port=8765, token="abc123")
        speedtest._device.clear()
        speedtest._device.update(srv=srv, chat=111, until=0)
        self.addCleanup(speedtest._device.clear)
        msg = SimpleNamespace(chat=SimpleNamespace(id=222), reply_text=AsyncMock())
        with patch.object(speedtest, "HOST", "192.168.1.2"):
            await speedtest.start_device(msg, SimpleNamespace())
        self.assertEqual(speedtest._device["chat"], 222)
        self.assertIn("http://192.168.1.2:8765/abc123/", msg.reply_text.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
