"""pi_scripts/cert_check.py: TLS certificate verdicts. analyze() is pure, so most cases are hand-made
getpeercert() dicts; the live cases run a local TLS server with certificates made by openssl.
Run from hermes/ssh-mcp: python -m unittest discover -s tests"""
import contextlib
import importlib.util
import io
import os
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
import unittest.mock

_P = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "pi_scripts", "cert_check.py")
_spec = importlib.util.spec_from_file_location("cert_check", _P)
cc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cc)

NOW = 1_800_000_000  # 2027-01-15T08:00:00Z
DAY = 86400


def gmt(t):
    return time.strftime("%b %d %H:%M:%S %Y GMT", time.gmtime(t))


def cert(days_left=60, started_days_ago=30, cn="jelly.example.com", issuer="Let's Encrypt", sans=("jelly.example.com",)):
    return {"subject": ((("commonName", cn),),),
            "issuer": ((("countryName", "US"),), (("organizationName", issuer),), (("commonName", "R11"),)),
            "notBefore": gmt(NOW - started_days_ago * DAY), "notAfter": gmt(NOW + days_left * DAY),
            "subjectAltName": tuple(("DNS", s) for s in sans)}


class Verdicts(unittest.TestCase):
    def test_ok(self):
        lines, v = cc.analyze(cert(60), NOW, None, "jelly.example.com")
        self.assertTrue(v.startswith("OK:"), v)
        self.assertIn("60 days left", v)
        self.assertIn("issued by: Let's Encrypt", "\n".join(lines))

    def test_dates_are_on_the_pis_clock(self):
        with unittest.mock.patch.dict(os.environ, {"TZ": "Etc/UTC"}):
            time.tzset()
            lines, _ = cc.analyze(cert(60), NOW, None, "x")
        time.tzset()
        self.assertIn("to 2027-03-16 10:00 (the Pi's local time)", "\n".join(lines))

    def test_expiring_soon_is_warning(self):
        _, v = cc.analyze(cert(5), NOW, None, "jelly.example.com")
        self.assertTrue(v.startswith("WARNING:"), v)
        self.assertIn("renewal", v)

    def test_expired_wins_over_verify_error(self):
        _, v = cc.analyze(cert(-3), NOW, "certificate has expired", "jelly.example.com")
        self.assertTrue(v.startswith("PROBLEM: certificate EXPIRED 3 day"), v)

    def test_not_yet_valid_points_at_the_clock(self):
        _, v = cc.analyze(cert(60, started_days_ago=-2), NOW, None, "x")
        self.assertIn("not valid yet", v)
        self.assertIn('system_check(check="time")', v)

    def test_wrong_name(self):
        _, v = cc.analyze(cert(60), NOW, "Hostname mismatch, certificate is not valid for 'other.example.com'.",
                          "other.example.com")
        self.assertEqual(v, "PROBLEM: certificate not trusted: it is not valid for the name 'other.example.com'")

    def test_self_signed(self):
        c = cert(60)
        c["issuer"] = c["subject"]
        lines, v = cc.analyze(c, NOW, "self-signed certificate", "jelly.example.com")
        self.assertIn("self-signed, so nothing trusts it", v)
        self.assertIn("(self-signed)", "\n".join(lines))

    def test_missing_chain(self):
        _, v = cc.analyze(cert(60), NOW, "unable to get local issuer certificate", "x")
        self.assertIn("full chain", v)

    def test_many_names_are_capped(self):
        lines, _ = cc.analyze(cert(sans=[f"h{i}.example.com" for i in range(20)]), NOW, None, "h0.example.com")
        self.assertIn("20 name(s)", lines[0])
        self.assertIn(" ...", lines[0])
        self.assertNotIn("h9.example.com", lines[0])

    def test_missing_dates(self):
        _, v = cc.analyze({"subject": ((("commonName", "x"),),)}, NOW, None, "x")
        self.assertEqual(v, "OK: trusted (expiry date unknown)")


class Targets(unittest.TestCase):
    def test_forms(self):
        self.assertEqual(cc.parse_target("example.com"), ("example.com", 443))
        self.assertEqual(cc.parse_target(" example.com:8920 "), ("example.com", 8920))
        self.assertEqual(cc.parse_target("https://example.com/web/index.html"), ("example.com", 443))
        self.assertEqual(cc.parse_target("HTTPS://10.0.0.5:8443/x"), ("10.0.0.5", 8443))

    def test_refused(self):
        for bad in ("", "-oProxyCommand=x", "a b", "ex;ample.com", "example.com:0", "example.com:99999",
                    "example.com:http", "$(id)"):
            self.assertIsNone(cc.parse_target(bad), bad)


def _openssl(*args, cwd):
    subprocess.run(["openssl", *args], cwd=cwd, check=True, capture_output=True)


@unittest.skipUnless(shutil.which("openssl"), "openssl not installed")
class Live(unittest.TestCase):
    """A real handshake against a local server: a CA signs 'localhost', then the check verifies it."""

    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp()
        d = cls.dir
        _openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", "ca.key", "-out", "ca.pem",
                 "-days", "30", "-subj", "/O=Test CA/CN=Test CA", "-addext", "basicConstraints=critical,CA:TRUE",
                 "-addext", "keyUsage=critical,keyCertSign,cRLSign", cwd=d)
        _openssl("req", "-newkey", "rsa:2048", "-nodes", "-keyout", "srv.key", "-out", "srv.csr",
                 "-subj", "/CN=localhost", cwd=d)
        with open(os.path.join(d, "ext"), "w") as f:
            f.write("subjectAltName=DNS:localhost\nsubjectKeyIdentifier=hash\n"
                    "authorityKeyIdentifier=keyid,issuer\nextendedKeyUsage=serverAuth\n")
        _openssl("x509", "-req", "-in", "srv.csr", "-CA", "ca.pem", "-CAkey", "ca.key", "-CAcreateserial",
                 "-out", "srv.pem", "-days", "5", "-extfile", "ext", cwd=d)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(os.path.join(d, "srv.pem"), os.path.join(d, "srv.key"))
        cls.sock = socket.socket()
        cls.sock.bind(("127.0.0.1", 0))
        cls.sock.listen(8)
        cls.port = cls.sock.getsockname()[1]
        cls.ctx = ctx
        threading.Thread(target=cls._serve, daemon=True).start()

    @classmethod
    def _serve(cls):
        while True:
            try:
                conn, _ = cls.sock.accept()
            except OSError:
                return
            try:
                with cls.ctx.wrap_socket(conn, server_side=True) as t:
                    t.recv(1)
            except (OSError, ssl.SSLError):
                pass

    @classmethod
    def tearDownClass(cls):
        cls.sock.close()
        shutil.rmtree(cls.dir, ignore_errors=True)

    def run_main(self, target, cafile=None):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cc.main(target, cafile=cafile)
        return out.getvalue()

    def test_trusted_but_expiring(self):
        out = self.run_main(f"localhost:{self.port}", cafile=os.path.join(self.dir, "ca.pem"))
        self.assertIn("certificate for: localhost", out)
        self.assertIn("issued by: Test CA", out)
        self.assertIn("VERDICT: WARNING: certificate expires in 5 day(s)", out)

    def test_untrusted_issuer_still_shows_the_certificate(self):
        out = self.run_main(f"localhost:{self.port}")   # system trust store: our test CA is unknown
        self.assertIn("certificate for: localhost", out)
        self.assertIn("VERDICT: PROBLEM: certificate not trusted", out)

    def test_wrong_name(self):
        out = self.run_main(f"127.0.0.1:{self.port}", cafile=os.path.join(self.dir, "ca.pem"))
        self.assertIn("VERDICT: PROBLEM: certificate not trusted: it is not valid for the name '127.0.0.1'", out)

    def test_nothing_listening(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        out = self.run_main(f"localhost:{port}")
        self.assertIn(f"VERDICT: PROBLEM: no TLS connection to localhost:{port}", out)
        self.assertIn('check="port"', out)


class Tool(unittest.TestCase):
    """network_check(check="cert") in server.py sends cert_check.py to the Pi with the target as one argument."""

    @classmethod
    def setUpClass(cls):
        import sys
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        try:
            import server
        except ImportError as e:  # the server's own packages (mcp, asyncssh) are missing
            raise unittest.SkipTest(f"server.py imports failed: {e}")
        cls.server = server

    def call(self, **kw):
        import asyncio
        sent = []

        async def fake_py_on(host, script, args, timeout=60, data=False):
            sent.append((host, script, args))
            return "VERDICT: OK"
        orig = self.server._py_on
        self.server._py_on = fake_py_on
        try:
            return asyncio.run(self.server.network_check(**kw)), sent
        finally:
            self.server._py_on = orig

    def test_sends_the_script_with_the_target(self):
        out, sent = self.call(check="cert", target="192.168.1.3:8920")
        self.assertEqual(out, "VERDICT: OK")
        self.assertEqual(sent, [("pi", self.server._CERT_PY, ["192.168.1.3:8920"])])
        self.assertIn("def analyze(", self.server._CERT_PY)

    def test_outside_target_is_held(self):       # The owner's Allow first: see test_outside.py
        out, sent = self.call(check="cert", target="jelly.example.com:8920")
        self.assertIn("url: cert://jelly.example.com:8920", out)
        self.assertEqual(sent, [])

    def test_target_required(self):
        out, sent = self.call(check="cert")
        self.assertTrue(out.startswith("ERROR: 'target' is required"), out)
        self.assertEqual(sent, [])

    def test_unknown_check_lists_cert(self):
        out, _ = self.call(check="nope")
        self.assertIn("cert", out)


if __name__ == "__main__":
    unittest.main()
