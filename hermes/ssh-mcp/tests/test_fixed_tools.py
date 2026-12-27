"""The tools that need no approval and take a path or a name (log_search, ssh_diagnose, storage_diagnose, code_read
and the like) can't be pointed at a login file. Nothing runs: run_on is replaced, and code_read gets a made-up repo.
Run from hermes/ssh-mcp:  python -m unittest discover -s tests"""
import asyncio
import os
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server  # noqa: E402

PATHS = ["/home/pi/.config/gh/hosts.yml", "~/.codex/auth.json", "/home/pi/.config", "/home/pi", "/", "",
         "/var/log/../../home/pi/.netrc", "/var/log/../../home/pi", "../../home/pi/.netrc", "/var/logs/x", "/etc/gsbot.conf",
         "/mnt/HDD/appdata/sonarr/config/sonarr.db", "/proc/self/root/home/pi/.netrc", "/var/log/$HOME/../../../home/pi/.netrc"]
NAMES = ["/home/pi/.netrc", "../../home/pi/.netrc", "x -D /home/pi", "x --file=/home/pi/.netrc", "$(cat ~/.netrc)", "x;cat ~/.netrc",
         "x\ncat ~/.netrc", "-D/home/pi", "--file", "-Hevil.example", "--host", "-f"]


class FixedTools(unittest.TestCase):
    def call(self, tool, **kw):
        with patch.object(server, "run_on", AsyncMock(return_value="ran")) as ro:
            return asyncio.run(getattr(server, tool)(**kw)), ro

    def refused(self, tool, **kw):
        with self.subTest(tool=tool, **kw):
            out, ro = self.call(tool, **kw)
            ro.assert_not_called()
            self.assertTrue(out.startswith("ERROR"), out)

    def test_log_files_only_from_var_log(self):
        for p in PATHS:
            self.refused("ssh_diagnose", check="log_file", path=p)
            self.refused("ssh_read_log", host="pi", path=p)

    def test_a_log_path_is_one_quoted_word(self):
        _, ro = self.call("ssh_diagnose", check="log_file", path="/var/log/x $(cat F) *")
        self.assertEqual(ro.call_args.args[1], "tail -n 100 '/var/log/x $(cat F) *'")

    def test_names_cannot_be_paths_or_flags(self):
        for n in NAMES:
            self.refused("log_search", text="MADEUP", where=n)
            self.refused("ssh_diagnose", check="service_status", service=n)
            self.refused("ssh_diagnose", check="service_logs", service=n)
            self.refused("ssh_diagnose", check="container_logs", container=n)
            self.refused("container_check", container=n)

    def test_space_hogs_prints_sizes_only(self):
        for tool, kw in (("storage_diagnose", {"host": "pi"}), ("ssh_diagnose", {})):
            _, ro = self.call(tool, check="space_hogs", path="/home/pi/.config", **kw)
            self.assertIn("du -xh --max-depth=1 /home/pi/.config 2>/dev/null | sort -h | tail", ro.call_args.args[1])
            for p in ("/etc", "/", "~/.config", "/home/pi/../../etc", "/home/pi/$(cat F)", "/home/pi/x;cat F", "/home/pi --files0-from=F"):
                self.refused(tool, check="space_hogs", path=p, **kw)

    def test_the_other_checks_ignore_a_path(self):
        for c in server.STORAGE_CHECKS:
            if c != "space_hogs":
                with self.subTest(check=c):
                    _, ro = self.call("storage_diagnose", host="pi", check=c, path="/home/pi/.netrc")
                    self.assertNotIn(".netrc", ro.call_args.args[1])

    def test_code_read_only_reads_the_bots_code(self):
        with tempfile.TemporaryDirectory() as d:
            bot = os.path.join(d, "scripts", "gsbot")
            os.makedirs(bot)
            for n in ("a.py", ".env", ".env.md", "subscribers.json", "x.conf"):
                with open(os.path.join(bot, n), "w", encoding="utf-8") as f:
                    f.write("MADEUP\n")
            with open(os.path.join(d, "vpn.env"), "w", encoding="utf-8") as f:
                f.write("MADEUP\n")
            os.symlink(os.path.join(d, "vpn.env"), os.path.join(bot, "link.py"))
            with patch.object(server, "CODE_SOURCE_DIR", d), patch.dict(server._code, {"base": "", "at": 0.0, "files": {}, "texts": {}}):
                self.assertIn("MADEUP", asyncio.run(server.code_read("scripts/gsbot/a.py")))
                for p in (".env", ".env.md", "subscribers.json", "x.conf", "../../vpn.env", "./.env", "x/../.env", "..\\..\\vpn.env", "", "."):
                    with self.subTest(path=p):
                        out = asyncio.run(server.code_read("scripts/gsbot/" + p))
                        self.assertNotIn("MADEUP", out)
                for p in (os.path.join(d, "vpn.env"), "vpn.env", "~/.codex/auth.json", "/home/pi/.config/gh/hosts.yml"):
                    with self.subTest(path=p):
                        self.assertTrue(asyncio.run(server.code_read(p)).startswith("ERROR"))


if __name__ == "__main__":
    unittest.main()
