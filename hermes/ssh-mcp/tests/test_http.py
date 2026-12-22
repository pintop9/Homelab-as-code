"""http_request / http_send in server.py: status, headers, body formatting, redaction, redirects,
blocked addresses. Run from hermes/ssh-mcp:  python -m unittest discover -s tests
A real HTTP server on 127.0.0.1 answers; the address check is patched to let loopback through."""
import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server  # noqa: E402

SEEN = []


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body=b"", ctype="application/json", extra=()):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in extra:
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):
        SEEN.append((self.command, self.path, dict(self.headers), b""))
        if self.path == "/json":
            self._send(200, b'{"ok": true, "items": [1, 2]}', extra=[("Set-Cookie", "sid=abc123")])
        elif self.path == "/secret":
            self._send(200, b'{"api_key": "abcdef123456", "name": "x"}')
        elif self.path == "/html":
            self._send(200, b"<html><head><title>Hi</title><script>x()</script></head><body><p>Hello</p></body></html>",
                       "text/html; charset=utf-8")
        elif self.path == "/redir":
            self._send(302, b"", extra=[("Location", "/json")])
        elif self.path == "/err":
            self._send(500, b'{"error": "boom"}')
        elif self.path == "/big":
            self._send(200, b"a" * 20000, "text/plain")
        elif self.path == "/bin":
            self._send(200, b"\x00\x01\x02", "application/octet-stream")
        else:
            self._send(404, b"nope", "text/plain")

    do_HEAD = do_GET
    _orig_get = do_GET

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n)
        SEEN.append((self.command, self.path, dict(self.headers), body))
        if self.path == "/redir":
            self._send(307, b"", extra=[("Location", "/json")])
        else:
            self._send(201, json.dumps({"got": body.decode()}).encode())

    do_DELETE = do_PUT = do_PATCH = do_POST


class HttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def setUp(self):
        SEEN.clear()
        p = patch.object(server, "_web_ok", lambda host: None)
        p.start()
        self.addCleanup(p.stop)

    def test_get_json(self):
        out = server.http_request(self.base + "/json")
        self.assertIn("HTTP 200", out)
        self.assertIn('"ok": true', out)
        self.assertIn("Content-Type: application/json", out)
        self.assertIn("Set-Cookie: [hidden]", out)
        self.assertNotIn("abc123", out)

    def test_body_is_redacted(self):
        out = server.http_request(self.base + "/secret")
        self.assertNotIn("abcdef123456", out)
        self.assertIn("REDACTED", out)

    def test_sent_header_values_never_echoed(self):
        out = server.http_request(self.base + "/json", headers="Authorization: Bearer supersecrettoken\nX-A: 1")
        self.assertNotIn("supersecrettoken", out)
        self.assertEqual(SEEN[0][2].get("Authorization"), "Bearer supersecrettoken")
        self.assertEqual(SEEN[0][2].get("X-A"), "1")

    def test_headers_as_json(self):
        server.http_request(self.base + "/json", headers='{"Accept": "text/plain"}')
        self.assertEqual(SEEN[0][2].get("Accept"), "text/plain")

    def test_bad_header_refused(self):
        out = server.http_request(self.base + "/json", headers='{"Bad Name": "x"}')
        self.assertTrue(out.startswith("ERROR"))
        self.assertEqual(SEEN, [])

    def test_html_as_text(self):
        out = server.http_request(self.base + "/html")
        self.assertIn("title: Hi", out)
        self.assertIn("Hello", out)
        self.assertNotIn("x()", out)

    def test_redirect_followed_for_get(self):
        out = server.http_request(self.base + "/redir")
        self.assertIn("HTTP 200", out)
        self.assertIn("redirects: 302", out)

    def test_error_status_still_shows_body(self):
        out = server.http_request(self.base + "/err")
        self.assertIn("HTTP 500", out)
        self.assertIn("boom", out)

    def test_head_has_no_body(self):
        out = server.http_request(self.base + "/json", method="HEAD")
        self.assertIn("HTTP 200", out)
        self.assertNotIn("body:", out)

    def test_body_capped(self):
        out = server.http_request(self.base + "/big", max_chars=500)
        self.assertIn("more characters cut", out)
        self.assertLess(len(out), 1500)

    def test_binary_not_shown(self):
        out = server.http_request(self.base + "/bin")
        self.assertIn("not shown", out)

    def test_request_refuses_write_methods(self):
        out = server.http_request(self.base + "/json", method="POST")
        self.assertIn("http_send", out)
        self.assertEqual(SEEN, [])

    def test_send_posts_json(self):
        out = server.http_send(self.base + "/x", "POST", body='{"a": 1}')
        self.assertIn("HTTP 201", out)
        self.assertEqual(SEEN[0][0], "POST")
        self.assertEqual(SEEN[0][3], b'{"a": 1}')
        self.assertEqual(SEEN[0][2].get("Content-Type"), "application/json")

    def test_send_scalar_json(self):
        server.http_send(self.base + "/x", "PUT", body="true")
        self.assertEqual(SEEN[0][2].get("Content-Type"), "application/json")
        server.http_send(self.base + "/x", "PUT", body="hello")
        self.assertTrue(SEEN[1][2].get("Content-Type").startswith("text/plain"))

    def test_auth_dropped_when_redirect_changes_origin(self):
        other = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=other.serve_forever, daemon=True).start()
        self.addCleanup(other.shutdown)
        target = f"http://127.0.0.1:{other.server_address[1]}/json"
        with patch.object(H, "do_GET", lambda h: (SEEN.append((h.command, h.path, dict(h.headers), b"")),
                                                  h._send(302, b"", extra=[("Location", target)])
                                                  if h.server is self.srv else H._orig_get(h))):
            server.http_request(self.base + "/go", headers="Authorization: Bearer abcdefgh123")
        self.assertEqual(SEEN[0][2].get("Authorization"), "Bearer abcdefgh123")
        self.assertIsNone(SEEN[1][2].get("Authorization"))      # same host, other port

    def test_send_does_not_follow_redirects(self):
        out = server.http_send(self.base + "/redir", "POST", body="x")
        self.assertIn("HTTP 307", out)
        self.assertEqual(len(SEEN), 1)

    def test_send_unknown_method(self):
        self.assertTrue(server.http_send(self.base + "/x", "TRACE").startswith("ERROR"))

    def test_refused_connection_is_text(self):
        out = server.http_request("http://127.0.0.1:1/")
        self.assertTrue(out.startswith("ERROR"))

    def test_only_http(self):
        self.assertTrue(server.http_request("file:///etc/passwd").startswith("ERROR"))


class BlockTests(unittest.TestCase):
    def test_loopback_blocked(self):
        out = server.http_request("http://127.0.0.1:9/")
        self.assertIn("blocked", out)


if __name__ == "__main__":
    unittest.main()
