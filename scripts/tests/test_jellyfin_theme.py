"""jellyfin/: theme.css loads nothing from other sites, and apply-theme.py sets and restores only the CSS (a fake Jellyfin here)."""
import contextlib
import importlib.util
import io
import json
import os
import re
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ci_ports import local_server  # noqa: E402  the Pi's runner may only reach some ports

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("apply_theme", ROOT / "jellyfin" / "apply-theme.py")
t = importlib.util.module_from_spec(spec)
spec.loader.exec_module(t)

KEY = "fake"
THEME = (ROOT / "jellyfin" / "theme.css").read_bytes().decode()
OLD = 'body { color: red } /* Grüße */\r\n@import url("x");\n'
OTHER = {"LoginDisclaimer": "Hello", "SplashscreenEnabled": True}


class Fake(BaseHTTPRequestHandler):
    conf: dict = {}
    posts: int = 0

    def log_message(self, *a):
        pass

    def reply(self, code, body=""):
        self.send_response(code)
        self.end_headers()
        self.wfile.write(body.encode())

    def do_GET(self):
        if self.headers.get("Authorization") != f'MediaBrowser Token="{KEY}"':
            return self.reply(401)
        self.reply(200, json.dumps(Fake.conf)) if self.path == "/System/Configuration/branding" else self.reply(404)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.headers.get("Authorization") != f'MediaBrowser Token="{KEY}"':
            return self.reply(401)
        Fake.conf, Fake.posts = body, Fake.posts + 1
        self.reply(204)


class ApplyThemeTest(unittest.TestCase):
    def setUp(self):
        Fake.conf, Fake.posts = {**OTHER, "CustomCss": OLD}, 0
        self.server = local_server(HTTPServer, Fake)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.backup = Path(tmp.name) / "new" / "before.css"

    def run_it(self, *args, key=KEY):
        env = {"JELLYFIN_URL": f"http://127.0.0.1:{self.server.server_address[1]}/", "JELLYFIN_API_KEY": key,
               "JELLYFIN_THEME_BACKUP": str(self.backup)}
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = t.main(list(args))
        return code, out.getvalue()

    def test_apply_twice_then_undo(self):
        self.assertEqual(self.run_it("--check")[0], 1)
        self.assertEqual(self.run_it()[0], 0)
        self.assertEqual(Fake.conf, {**OTHER, "CustomCss": THEME})
        self.assertEqual(self.run_it("--check")[0], 0)
        self.assertEqual(self.run_it()[0], 0)
        self.assertEqual(Fake.posts, 1)   # the second run sent nothing
        self.assertEqual(self.run_it("--undo")[0], 0)
        self.assertEqual(Fake.conf, {**OTHER, "CustomCss": OLD})

    def test_updating_the_theme_keeps_the_first_backup(self):
        self.run_it()
        Fake.conf["CustomCss"] = t.MARK + " an older version */"
        code, out = self.run_it("--check")
        self.assertEqual((code, "older version" in out), (1, True))
        self.run_it()
        self.assertEqual(self.backup.read_bytes().decode(), OLD)

    def test_undo_leaves_css_that_is_not_ours(self):
        self.assertEqual(self.run_it("--undo")[0], 0)
        self.assertEqual((Fake.conf["CustomCss"], Fake.posts), (OLD, 0))

    def test_no_css_before(self):
        Fake.conf = {"SplashscreenEnabled": False}   # Jellyfin leaves an empty field out
        self.run_it()
        self.run_it("--undo")
        self.assertEqual(Fake.conf["CustomCss"], "")

    def test_wrong_key_changes_nothing_and_is_not_printed(self):
        for args in ((), ("--undo",), ("--check",)):
            code, out = self.run_it(*args, key="wrong-key")
            self.assertEqual(code, 1)
            self.assertIn("refused the API key", out)
            self.assertNotIn("wrong-key", out)
        self.assertEqual((Fake.conf["CustomCss"], Fake.posts, self.backup.exists()), (OLD, 0, False))


class ThemeFileTest(unittest.TestCase):
    def test_loads_nothing_and_is_recognised(self):
        code = re.sub(r"/\*.*?\*/", "", THEME, flags=re.S)
        for word in ("@import", "url(", "@font-face", "://"):
            self.assertNotIn(word, code)
        self.assertEqual(code.count("{"), code.count("}"))
        self.assertTrue(THEME.startswith(t.MARK))


if __name__ == "__main__":
    unittest.main()
