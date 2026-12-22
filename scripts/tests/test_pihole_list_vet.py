"""Tests for scripts/pihole_list_vet.py (blocklists checked on the PR, before they reach the Pi).

Run: python3 -m unittest discover -s scripts/tests -v
Downloads are faked (fetch=...), except one test against a local HTTP server, so no network is needed.
"""
from __future__ import annotations

import contextlib
import http.server
import importlib.util
import io
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from ci_ports import local_server  # noqa: E402

spec = importlib.util.spec_from_file_location("plv", ROOT / "scripts" / "pihole_list_vet.py")
plv = importlib.util.module_from_spec(spec)
sys.modules["plv"] = plv
spec.loader.exec_module(plv)

FILLER = "".join(f"0.0.0.0 ad{i}.tracker.test\n" for i in range(150))


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.lists = d / "adlists.txt"
        self.never = d / "never-block.txt"
        self.never.write_text("# comment\nregion1.v2.argotunnel.com  tunnel edge\napi.telegram.org  the bot\n")
        self.env = {"PIHOLE_ADLISTS_FILE": str(self.lists), "PIHOLE_NEVER_BLOCK_FILE": str(self.never),
                    "PIHOLE_LIST_MIN_DOMAINS": ""}
        self.old = {k: os.environ.get(k) for k in self.env}
        os.environ.update(self.env)

    def tearDown(self) -> None:
        for k, v in self.old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def run_main(self, argv, pages: dict[str, str]) -> tuple[int, str]:
        def fetch(u: str) -> str:
            if u not in pages:
                raise RuntimeError("HTTP 404")
            return pages[u]
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = plv.main(argv, fetch=fetch)
        return rc, buf.getvalue()


class ParseTest(unittest.TestCase):
    def test_formats(self) -> None:
        text = ("! adblock header\n[Adblock Plus]\n# hosts comment\n"
                "||ads.example.com^\n||track.example.org^$important\n@@||allowed.example.com^\n"
                "0.0.0.0 a.example.net b.example.net # note\n127.0.0.1 localhost\n:: c.example.net\n"
                "plain.example.io\nhttps://not-a-domain.example/x\n\n")
        self.assertEqual(plv.parse_list(text), {
            "||ads.example.com^", "||track.example.org^", "a.example.net", "b.example.net",
            "c.example.net", "plain.example.io"})


class VetTest(Base):
    def test_clean_list_passes(self) -> None:
        self.lists.write_text("https://lists.test/a.txt  List A\n")
        rc, out = self.run_main([], {"https://lists.test/a.txt": FILLER})
        self.assertEqual(rc, 0, out)
        self.assertIn("✅ List A (https://lists.test/a.txt): 150 domains", out)

    def test_exact_and_parent_hits_fail(self) -> None:
        self.lists.write_text("https://lists.test/a.txt  A\nhttps://lists.test/b.txt  B\n")
        rc, out = self.run_main([], {
            "https://lists.test/a.txt": FILLER + "0.0.0.0 api.telegram.org\n",
            "https://lists.test/b.txt": FILLER + "||argotunnel.com^\n"})
        self.assertEqual(rc, 1)
        self.assertIn("would block api.telegram.org", out)
        self.assertIn("would block region1.v2.argotunnel.com (by ||argotunnel.com^)", out)
        self.assertIn("0 of 2 lists fine", out)

    def test_plain_parent_or_exception_does_not_hit(self) -> None:
        # a plain/hosts entry blocks only that exact name, and @@ is an exception
        self.lists.write_text("https://lists.test/a.txt\n")
        rc, out = self.run_main([], {"https://lists.test/a.txt": FILLER + "telegram.org\n0.0.0.0 argotunnel.com\n"
                                     "@@||api.telegram.org^\n"})
        self.assertEqual(rc, 0, out)

    def test_broken_lists_fail(self) -> None:
        self.lists.write_text("https://lists.test/gone.txt\nhttps://lists.test/page\nhttps://lists.test/tiny\n"
                              "file:///etc/pihole/local.txt  on the Pi\n")
        rc, out = self.run_main([], {"https://lists.test/page": "<!DOCTYPE html><html>GitHub</html>",
                                     "https://lists.test/tiny": "0.0.0.0 one.test\n"})
        self.assertEqual(rc, 1)
        self.assertIn("doesn't download (HTTP 404)", out)
        self.assertIn("downloads a web page", out)
        self.assertIn("only 1 domains", out)
        self.assertIn("⏭ file:///etc/pihole/local.txt", out)

    def test_urls_on_the_command_line_replace_the_file(self) -> None:
        self.lists.write_text("https://lists.test/a.txt\n")
        rc, out = self.run_main(["--json", "https://lists.test/new.txt"], {"https://lists.test/new.txt": FILLER})
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual([x["address"] for x in data["lists"]], ["https://lists.test/new.txt"])
        self.assertEqual(data["never_block"], 2)

    def test_shipped_files_parse(self) -> None:
        for k in self.env:
            os.environ.pop(k, None)
        self.assertTrue(plv.repo_lists(ROOT / "config" / "pihole" / "adlists.txt"))
        self.assertTrue(plv.read_never_block(ROOT / "config" / "pihole" / "never-block.txt"))

    def test_download_from_a_server(self) -> None:
        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = FILLER.encode() if self.path == "/ok" else b""
                self.send_response(200 if self.path == "/ok" else 404)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass
        srv = local_server(http.server.ThreadingHTTPServer, H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            self.assertEqual(plv.parse_list(plv.download(base + "/ok", 2**20)), plv.parse_list(FILLER))
            with self.assertRaisesRegex(RuntimeError, "HTTP 404"):
                plv.download(base + "/gone", 2**20, tries=1)
            with self.assertRaisesRegex(RuntimeError, "bigger than"):
                plv.download(base + "/ok", 100, tries=1)
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
