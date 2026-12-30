"""offsite_speed.py: the script it runs on the offsite box, reading its result, and the link it gives."""
import hashlib
import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import offsite_speed as ss

GOOD = {"download": 2_345_678_901.2, "upload": 1_234_567_890.0, "ping": 1.234,
        "server": {"sponsor": "fdcservers.net", "name": "Amsterdam", "id": "9913"},
        "share": "http://www.speedtest.net/result/16123456789.png", "client": {"ip": "203.0.113.9"}}


class RemoteScript(unittest.TestCase):
    def test_parses_in_posix_shells(self):
        checked = 0
        for sh in ("sh", "dash", "bash"):
            path = shutil.which(sh)
            if path:
                checked += 1
                p = subprocess.run([path, "-n"], input=ss.remote_script(), capture_output=True, text=True)
                self.assertEqual(p.returncode, 0, f"{sh}: {p.stderr}")
        self.assertGreater(checked, 0)

    def test_pinned_and_cleaned_up(self):
        s = ss.remote_script(limit=99)
        self.assertIn(ss.CLI_URL, s)
        self.assertIn(ss.CLI_SHA256, s)
        self.assertIn("v2.1.3", ss.CLI_URL)
        self.assertIn("timeout 99 ", s)
        self.assertIn("--share", s)
        self.assertIn("trap 'rm -rf", s)
        self.assertNotIn("pip", s)              # nothing is installed
        self.assertNotIn("accept-license", s)   # no licence is accepted

    def _run(self, payload: bytes, sha: str | None = None) -> str:
        """Run the real script with a fake curl that 'downloads' `payload` as the CLI."""
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        src = os.path.join(d, "payload")
        with open(src, "wb") as fh:
            fh.write(payload)
        curl = os.path.join(d, "curl")
        with open(curl, "w") as fh:
            fh.write("#!/bin/sh\nwhile [ $# -gt 0 ]; do [ \"$1\" = -o ] && { cp \"$PAYLOAD\" \"$2\"; exit 0; }; "
                     "shift; done\nexit 1\n")
        os.chmod(curl, os.stat(curl).st_mode | stat.S_IEXEC)
        tmp = os.path.join(d, "tmp")
        os.makedirs(tmp)
        env = dict(os.environ, PATH=d + os.pathsep + os.environ["PATH"], PAYLOAD=src, TMPDIR=tmp)
        with patch.object(ss, "CLI_SHA256", sha or hashlib.sha256(payload).hexdigest()):
            script = ss.remote_script(limit=30)
        p = subprocess.run(["sh", "-c", script], capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(os.listdir(tmp), [], "the temporary folder stays behind")
        return p.stdout

    def test_a_test_that_runs_out_of_time_says_so(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        src = os.path.join(d, "payload")
        payload = b"import time\ntime.sleep(10)\n"
        with open(src, "wb") as fh:
            fh.write(payload)
        curl = os.path.join(d, "curl")
        with open(curl, "w") as fh:
            fh.write("#!/bin/sh\nwhile [ $# -gt 0 ]; do [ \"$1\" = -o ] && { cp \"$PAYLOAD\" \"$2\"; exit 0; }; "
                     "shift; done\nexit 1\n")
        os.chmod(curl, os.stat(curl).st_mode | stat.S_IEXEC)
        env = dict(os.environ, PATH=d + os.pathsep + os.environ["PATH"], PAYLOAD=src)
        with patch.object(ss, "CLI_SHA256", hashlib.sha256(payload).hexdigest()):
            script = ss.remote_script(limit=1)
        out = subprocess.run(["sh", "-c", script], capture_output=True, text=True, env=env, timeout=30).stdout
        self.assertIn("ran out of time", ss.parse(out)["error"], repr(out))
        self.assertIn("OFFSITE_SPEEDTEST_SECONDS", ss.parse(out)["error"])

    def test_a_403_only_from_the_http_error(self):
        tb = ('result \nstderr   File "/tmp/sbspeed.Qx1/st.py", line 1403, in get_best_server'
              '    raise SpeedtestBestServerFailure(socket.timeout: timed out')
        self.assertNotIn("refused", ss.parse(tb)["error"])
        self.assertIn("refused the test (403)", ss.parse("result \nstderr ERROR: HTTP Error 403: Forbidden")["error"])

    def test_runs_the_checked_cli_and_reads_its_json(self):
        fake = ("import json, sys\nassert '--share' in sys.argv\nprint(json.dumps(%r))\n" % GOOD).encode()
        r = ss.parse(self._run(fake))
        self.assertEqual(r["number"], "16123456789", r)
        self.assertEqual(r["down"], 2345.7)
        self.assertEqual(r["up"], 1234.6)
        self.assertEqual(r["ping_ms"], 1.2)
        self.assertEqual(r["server"], "fdcservers.net, Amsterdam")
        self.assertEqual(r["error"], "")

    def test_a_warning_on_stderr_leaves_the_json_readable(self):
        """Python 3.12+ warns about speedtest-cli's datetime.utcnow(): that once hid the link."""
        fake = ("import json, sys, warnings\nassert '-W' not in sys.argv\n"
                "sys.stderr.write('st.py:951: DeprecationWarning: datetime.datetime.utcnow() is deprecated\\n')\n"
                "print(json.dumps(%r))\n" % GOOD).encode()
        r = ss.parse(self._run(fake))
        self.assertEqual(r["number"], "16123456789", r)
        self.assertEqual(r["error"], "")

    def test_its_error_line_is_passed_on_not_json(self):
        fake = b"import sys\nsys.stderr.write('Retrieving...\\nERROR: Unable to connect to servers to test latency.\\n')\nsys.exit(1)\n"
        r = ss.parse(self._run(fake))
        self.assertEqual(r["error"], "speedtest-cli: Unable to connect to servers to test latency.")

    def test_a_changed_download_is_never_run(self):
        out = self._run(b"print('ran')\n", sha="0" * 64)
        self.assertNotIn("ran", out)
        self.assertIn("didn't match", ss.parse(out)["error"])


class Parse(unittest.TestCase):
    def test_link_is_rebuilt_from_the_number(self):
        r = ss.parse("result " + json.dumps(GOOD))
        self.assertEqual(ss.links(r["number"]), ("https://www.speedtest.net/result/16123456789",
                                                 "https://www.speedtest.net/result/16123456789.png"))

    def test_other_share_addresses_are_not_passed_on(self):
        for share in ("http://evil.example/result/16123456789.png",
                      "http://www.speedtest.net/result/c/cec27908-d437.png",
                      "http://www.speedtest.net/result/123.png?x=1"):
            r = ss.parse("result " + json.dumps(dict(GOOD, share=share)))
            self.assertEqual(r["number"], "", share)
            self.assertIn("didn't give a result link", r["error"])

    def test_stray_text_before_the_json(self):
        body = "st.py:951: DeprecationWarning: datetime.datetime.utcnow() is deprecated " + json.dumps(GOOD)
        r = ss.parse("result " + body)
        self.assertEqual(r["number"], "16123456789")

    def test_broken_json_is_not_shown(self):
        r = ss.parse('result {"download": 1, "client": {"lat": "52.3759", "country": "NL"}')
        self.assertEqual(r["error"], "speedtest-cli's answer couldn't be read")

    def test_cli_errors(self):
        self.assertIn("403", ss.parse("result Cannot retrieve speedtest configuration ERROR: HTTP Error 403: Forbidden")["error"])
        self.assertIn("curl", ss.parse("nocurl")["error"])
        self.assertIn("python3", ss.parse("nopython")["error"])
        self.assertIn("GitHub", ss.parse("fetchfail")["error"])
        self.assertIn("no answer", ss.parse("")["error"])
        self.assertIn("timed out", ss.parse("timed out")["error"])

    def test_no_speeds_no_link(self):
        r = ss.parse("result " + json.dumps({"download": 0, "upload": 0, "share": None}))
        self.assertEqual(r["number"], "")
        self.assertEqual(r["error"], "speedtest-cli gave no result")


class Render(unittest.TestCase):
    def test_result_text(self):
        text = ss.render(ss.parse("result " + json.dumps(GOOD)))
        self.assertIn("https://www.speedtest.net/result/16123456789</code>", text)
        self.assertIn("https://www.speedtest.net/result/16123456789.png", text)
        self.assertIn("↓ 2,346 Mbit/s", text)
        self.assertNotIn("203.0.113.9", text)       # the offsite box's IP stays out

    def test_error_text_is_escaped(self):
        self.assertIn("&lt;b&gt;", ss.render({"error": "speedtest-cli: <b>"}))


class Setup(unittest.TestCase):
    def test_no_offsite_login(self):
        with patch.object(ss, "OFFSITE_ENV", "/nonexistent/offsite.env"):
            self.assertIsNone(ss._sync())
            self.assertIn("isn't set up", ss.run_test()["error"])

    def test_runs_over_the_sync_ssh(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        env = os.path.join(d, "offsite.env")
        with open(env, "w") as fh:
            fh.write("OFFSITE_SSH_HOST=box.example\nOFFSITE_SSH_USER=me\n")
        seen = {}

        def fake_ssh(cfg, command, timeout=120):
            seen.update(host=cfg.ssh_host, command=command, timeout=timeout)
            return 0, "result " + json.dumps(GOOD)
        with patch.object(ss, "OFFSITE_ENV", env):
            mod, cfg = ss._sync()
            with patch.object(mod, "ssh_run", fake_ssh), patch.object(ss, "_sync", return_value=(mod, cfg)):
                r = ss.run_test()
        self.assertEqual(seen["host"], "box.example")
        self.assertEqual(seen["command"], ss.remote_script())
        self.assertGreater(seen["timeout"], ss.LIMIT)
        self.assertEqual(r["number"], "16123456789")

    def test_speedtest_offers_the_button_only_with_a_offsite(self):
        import speedtest
        for ready, want in ((True, True), (False, False)):
            with patch.object(speedtest, "_offsite_ready", return_value=ready):
                data = [b.callback_data for row in speedtest._kb().inline_keyboard for b in row]
            self.assertEqual("sbs:ask" in data, want)


if __name__ == "__main__":
    unittest.main()
