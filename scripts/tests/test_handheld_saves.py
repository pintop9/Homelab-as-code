"""Tests for handheld game-save backups: scripts/handheld_saves.py (where saves land on the Pi, path
checks, nothing ever deleted), its two pc_remote.py endpoints, and handheld/save-backup.sh run for real
against the server with a fake muOS save folder.

Run: python3 -m unittest discover -s scripts/tests -v
"""
from __future__ import annotations

import io
import json
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import handheld_saves  # noqa: E402
import pc_remote  # noqa: E402
from ci_ports import local_server  # noqa: E402

REPO = Path(__file__).resolve().parents[2]
CLIENT = REPO / "handheld" / "save-backup.sh"
TOKEN = "s" * 32


def enc(path: str) -> str:
    return urllib.parse.quote(path, safe="")


class PathTest(unittest.TestCase):
    def test_good_paths(self) -> None:
        self.assertEqual(handheld_saves.check_path(enc("file/Snes9x/Chrono Trigger (USA).srm")),
                         ("file", "Snes9x", "Chrono Trigger (USA).srm"))
        self.assertEqual(handheld_saves.check_path(enc("state/PCSX-ReARMed/Crash ü.state1")),
                         ("state", "PCSX-ReARMed", "Crash ü.state1"))
        # the handheld sends every byte as %XX
        raw = "".join(f"%{b:02x}" for b in "file/a/b.srm".encode())
        self.assertEqual(handheld_saves.check_path(raw), ("file", "a", "b.srm"))

    def test_paths_that_could_escape_or_hide(self) -> None:
        for bad in (None, "", "file", "bios/x.bin", "../file/x", "file/../../etc/passwd", "file/./x",
                    "/file/x", "file//x", "file/.versions/x", "file/x/", "file\\..\\x", "file/a%00b",
                    "file/a\nb", "%ff%fe", "file/" + "a" * 201, "/".join(["file"] + ["a"] * 8)):
            with self.assertRaises(handheld_saves.SaveError, msg=repr(bad)):
                handheld_saves.check_path(enc(bad) if bad and "%" not in bad else bad)

    def test_device(self) -> None:
        self.assertEqual(handheld_saves.check_device(None), "rg40xxh")
        self.assertEqual(handheld_saves.check_device("RG40XXH"), "rg40xxh")
        for bad in ("../x", "a b", "-x", "a" * 33, ".versions"):
            with self.assertRaises(handheld_saves.SaveError):
                handheld_saves.check_device(bad)


class StoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def put(self, data: bytes, path=("file", "Snes9x", "Game.srm"), now: float = 0.0) -> str:
        return handheld_saves.store(self.root, "rg40xxh", path, io.BytesIO(data), len(data), now=now)

    def test_new_same_updated_and_nothing_deleted(self) -> None:
        self.assertEqual(self.put(b"one"), "new")
        self.assertEqual(self.put(b"one"), "same")
        self.assertEqual(self.put(b"two", now=86400), "updated")
        self.assertEqual(self.put(b"three", now=86400), "updated")   # same second: both old copies kept
        dest = self.root / "rg40xxh" / "file" / "Snes9x" / "Game.srm"
        self.assertEqual(dest.read_bytes(), b"three")
        versions = sorted((self.root / "rg40xxh" / ".versions" / "file" / "Snes9x").iterdir())
        self.assertEqual([v.name for v in versions], ["Game.srm.19700102-000000", "Game.srm.19700102-000000-1"])
        self.assertEqual([v.read_bytes() for v in versions], [b"one", b"two"])
        leftovers = [p for p in self.root.rglob(".upload-*")]
        self.assertEqual(leftovers, [])

    def test_refuses_without_a_folder_and_when_too_big_or_short(self) -> None:
        with self.assertRaises(handheld_saves.SaveError) as e:
            handheld_saves.store(None, "rg40xxh", ("file", "x"), io.BytesIO(b"x"), 1)
        self.assertEqual(e.exception.code, 503)
        with self.assertRaises(handheld_saves.SaveError) as e:
            handheld_saves.store(self.root / "not-mounted", "rg40xxh", ("file", "x"), io.BytesIO(b"x"), 1)
        self.assertEqual(e.exception.code, 503)
        self.assertFalse((self.root / "not-mounted").exists())
        with mock.patch.dict(os.environ, {"PC_REMOTE_SAVES_MAX_MB": "1"}):
            with self.assertRaises(handheld_saves.SaveError) as e:
                handheld_saves.store(self.root, "rg40xxh", ("file", "x"), io.BytesIO(b""), (1 << 20) + 1)
        self.assertEqual(e.exception.code, 413)
        with self.assertRaises(handheld_saves.SaveError) as e:
            handheld_saves.store(self.root, "rg40xxh", ("file", "x"), io.BytesIO(b"ab"), 5)
        self.assertEqual(e.exception.code, 400)
        self.assertFalse((self.root / "rg40xxh" / "file" / "x").exists())

    def test_keeps_free_space(self) -> None:
        with mock.patch.dict(os.environ, {"PC_REMOTE_SAVES_MIN_FREE_MB": str(10 ** 9)}):
            with self.assertRaises(handheld_saves.SaveError) as e:
                self.put(b"x")
        self.assertEqual(e.exception.code, 507)

    def test_symlink_out_of_the_folder_is_refused(self) -> None:
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        (self.root / "rg40xxh" / "file").mkdir(parents=True)
        (self.root / "rg40xxh" / "file" / "Snes9x").symlink_to(outside.name)
        with self.assertRaises(handheld_saves.SaveError):
            self.put(b"x")
        self.assertEqual(list(Path(outside.name).iterdir()), [])

    def test_summary_and_done_body(self) -> None:
        self.assertEqual(handheld_saves.summary("rg40xxh", {"new": 2, "updated": 1, "same": 0, "failed": 0}),
                         "💾 Handheld saves (rg40xxh): 2 new, 1 updated")
        self.assertIn("❌", handheld_saves.summary("rg40xxh", {"failed": 1}))
        self.assertEqual(handheld_saves.check_done({"new": 1}), {"new": 1, "updated": 0, "same": 0, "failed": 0})
        for bad in ({"new": -1}, {"new": "1"}, {"new": True}, {"failed": 10 ** 9}):
            with self.assertRaises(ValueError):
                handheld_saves.check_done(bad)


class _Server(unittest.TestCase):
    """pc_remote's real handler on a local port, saving into a temp folder."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "saves"
        self.root.mkdir()
        env = mock.patch.dict(os.environ, {"PC_REMOTE_SAVES_DIR": str(self.root)})
        env.start()
        self.addCleanup(env.stop)
        self.sent: list[str] = []
        runs = pc_remote.Runs(runner=lambda job, log: "done", notify=self.sent.append)
        self.httpd = local_server(ThreadingHTTPServer, pc_remote.make_handler(TOKEN, runs, state=lambda: "off"))
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.tmp.cleanup()

    def post(self, path: str, data: bytes, headers: dict) -> tuple[int, dict]:
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"null")

    def upload(self, rel: str, data: bytes, token: str = TOKEN) -> tuple[int, dict]:
        return self.post("/api/saves/upload", data, {"X-Token": token, "X-Save-Path": enc(rel)})


class ServerTest(_Server):
    def test_upload_needs_the_token_and_a_good_path(self) -> None:
        self.assertEqual(self.upload("file/a/b.srm", b"x", token="nope")[0], 401)
        self.assertEqual(self.upload("../../x", b"x")[0], 400)
        self.assertEqual(self.upload("file/a/b.srm", b"x"), (200, {"stored": "new"}))
        self.assertEqual(self.upload("file/a/b.srm", b"x"), (200, {"stored": "same"}))
        self.assertEqual((self.root / "rg40xxh" / "file" / "a" / "b.srm").read_bytes(), b"x")

    def test_off_when_not_set_up(self) -> None:
        with mock.patch.dict(os.environ, {"PC_REMOTE_SAVES_DIR": ""}):
            self.assertEqual(self.upload("file/a/b.srm", b"x")[0], 503)

    def test_done_posts_to_telegram(self) -> None:
        code, _ = self.post("/api/saves/done", json.dumps({"new": 3, "same": 5}).encode(),
                            {"X-Token": TOKEN, "Content-Type": "application/json"})
        self.assertEqual(code, 200)
        self.assertEqual(self.sent, ["💾 Handheld saves (rg40xxh): 3 new, 5 already backed up"])
        self.assertEqual(self.post("/api/saves/done", b'{"new": "x"}', {"X-Token": TOKEN})[0], 400)

    def raw(self, request: bytes) -> bytes:
        host, port = self.httpd.server_address[:2]
        with socket.create_connection((host, port), timeout=5) as s:
            s.sendall(request)
            return s.recv(200)   # a hang (the old bug) raises socket.timeout here

    def test_negative_content_length_is_refused_not_waited_on(self) -> None:
        for path in ("/api/saves/done", "/api/saves/upload", "/api/run"):
            answer = self.raw(f"POST {path} HTTP/1.1\r\nHost: pi\r\nX-Token: {TOKEN}\r\n"
                              f"X-Save-Path: {enc('file/a/b.srm')}\r\nContent-Length: -1\r\n\r\n{{}}".encode())
            self.assertRegex(answer, rb"^HTTP/1\.[01] 4(00|11) ", path)


@unittest.skipUnless(shutil.which("sh") and shutil.which("curl") and shutil.which("od"),
                     "needs sh, curl and od")
class ClientTest(_Server):
    """handheld/save-backup.sh against the real handler, with a fake /run/muos/storage/save."""

    def run_client(self, http: str = "curl") -> subprocess.CompletedProcess:
        return subprocess.run(["sh", str(CLIENT)], env=self.client_env(http), capture_output=True, text=True,
                              timeout=60)

    def client_env(self, http: str = "curl", url: str = "") -> dict:
        work = Path(self.tmp.name)
        conf = work / "save-backup.conf"
        conf.write_text(f"PI_URL={url or self.base}/\nPI_TOKEN={TOKEN}\nDEVICE=rg40xxh\nSAVE_ROOT={work / 'save'}\n")
        env = dict(os.environ, SAVE_BACKUP_CONF=str(conf), SAVE_BACKUP_SENT=str(work / "sent"),
                   TMPDIR=str(work))
        env.pop("http_proxy", None)
        env.pop("HTTP_PROXY", None)
        env["NO_PROXY"] = env["no_proxy"] = "127.0.0.1"
        if http == "wget":
            bin_dir = work / "bin"
            bin_dir.mkdir(exist_ok=True)
            for tool in ("sh", "od", "tr", "sed", "find", "stat", "grep", "mktemp", "cat", "cp", "mv", "rm",
                         "rmdir", "mkdir", "touch", "dirname", "sleep", "wget"):
                if not (bin_dir / tool).exists() and shutil.which(tool):
                    (bin_dir / tool).symlink_to(shutil.which(tool))
            env["PATH"] = str(bin_dir)
        return env

    def make_saves(self) -> Path:
        save = Path(self.tmp.name) / "save"
        (save / "file" / "Snes9x").mkdir(parents=True)
        (save / "state" / "PCSX-ReARMed").mkdir(parents=True)
        (save / "file" / "Snes9x" / "Chrono Trigger (USA) [!].srm").write_bytes(b"\x00\x01save")
        (save / "state" / "PCSX-ReARMed" / "Crash 'ü' & co.state").write_bytes(b"state" * 1000)
        (save / "file" / "Snes9x" / ".DS_Store").write_bytes(b"junk")
        return save

    def test_syntax(self) -> None:
        subprocess.run(["sh", "-n", str(CLIENT)], check=True)

    def test_sends_each_save_once_and_deletes_nothing(self) -> None:
        save = self.make_saves()
        before = sorted(p.relative_to(save) for p in save.rglob("*"))
        r = self.run_client()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("new 2, updated 0, already on the Pi 0, failed 0", r.stdout)
        dev = self.root / "rg40xxh"
        self.assertEqual((dev / "file" / "Snes9x" / "Chrono Trigger (USA) [!].srm").read_bytes(), b"\x00\x01save")
        self.assertEqual((dev / "state" / "PCSX-ReARMed" / "Crash 'ü' & co.state").read_bytes(), b"state" * 1000)
        self.assertFalse((dev / "file" / "Snes9x" / ".DS_Store").exists())
        self.assertEqual(self.sent, ["💾 Handheld saves (rg40xxh): 2 new"])

        r = self.run_client()   # nothing changed: nothing sent, no Telegram post
        self.assertIn("new 0, updated 0, already on the Pi 0, failed 0", r.stdout)
        self.assertEqual(len(self.sent), 1)

        srm = save / "file" / "Snes9x" / "Chrono Trigger (USA) [!].srm"
        srm.write_bytes(b"\x00\x01save, later")
        os.utime(srm, (srm.stat().st_atime, srm.stat().st_mtime + 10))
        r = self.run_client()
        self.assertIn("new 0, updated 1", r.stdout)
        self.assertEqual((dev / "file" / "Snes9x" / "Chrono Trigger (USA) [!].srm").read_bytes(),
                         b"\x00\x01save, later")
        old = list((dev / ".versions" / "file" / "Snes9x").iterdir())
        self.assertEqual([p.read_bytes() for p in old], [b"\x00\x01save"])
        self.assertEqual(sorted(p.relative_to(save) for p in save.rglob("*")), before)   # handheld untouched

    def test_refused_saves_are_sent_again_next_time(self) -> None:
        self.make_saves()
        with mock.patch.dict(os.environ, {"PC_REMOTE_SAVES_DIR": ""}):   # Pi answers, but refuses saves
            r = self.run_client()
        self.assertEqual(r.returncode, 1)
        self.assertIn("failed 2", r.stdout)
        r = self.run_client()   # nothing was marked as sent, so it all goes now
        self.assertIn("new 2", r.stdout)

    def test_no_expect_100_continue(self) -> None:
        """curl asks "Expect: 100-continue" for bodies over 1 MB; the Pi never answers it, so each such
        save cost a 1 s wait. The script turns it off."""
        seen: list[str | None] = []
        handler = self.httpd.RequestHandlerClass

        class Recording(handler):
            def do_POST(self) -> None:
                seen.append(self.headers.get("Expect"))
                super().do_POST()

        self.httpd.RequestHandlerClass = Recording
        save = self.make_saves()
        (save / "state" / "PCSX-ReARMed" / "Big.state").write_bytes(b"s" * (2 << 20))
        r = self.run_client()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("new 3", r.stdout)
        self.assertTrue(seen)
        self.assertEqual([e for e in seen if e], [])

    def test_stops_on_term(self) -> None:
        """A shutdown's TERM ends the script (it used to clean up and then carry on with the loop)."""
        self.make_saves()
        # /health answers 404 under this prefix, so the script sits in its 6 x 5 s wait for the Pi
        p = subprocess.Popen(["sh", str(CLIENT)], env=self.client_env(url=self.base + "/no-pi"),
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        time.sleep(1)
        p.terminate()
        try:
            p.wait(timeout=12)   # the 5 s sleep in progress finishes, then it exits
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()
            self.fail("save-backup.sh kept going after TERM")
        finally:
            p.stdout.close()
        self.assertNotEqual(p.returncode, 0)
        self.assertFalse((Path(self.tmp.name) / "save-backup.lock").exists())

    @unittest.skipUnless(shutil.which("wget"), "needs wget")
    def test_wget_when_there_is_no_curl(self) -> None:
        self.make_saves()
        r = self.run_client(http="wget")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("new 2", r.stdout)


if __name__ == "__main__":
    unittest.main()
