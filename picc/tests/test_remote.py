"""PC backup mode: the SSH runner, and the "Pi down" checks and screen."""
import shlex
import unittest

from picc.remote import SSHRunner, diagnose, ssh_problem
from picc.source import Result

try:
    from picc.app import CommandCenter, DownScreen
    from picc.demo import DemoSource
    HAVE_TEXTUAL = True
except ImportError:
    HAVE_TEXTUAL = False

OK = Result(0, "")
DENIED = Result(255, "", "pi@10.0.0.2: Permission denied (publickey,password).")
TIMEOUT = Result(255, "", "ssh: connect to host 10.0.0.2 port 22: Connection timed out")


class Runner(unittest.TestCase):
    def test_command_is_one_quoted_argument(self):
        r = SSHRunner("pi@10.0.0.2", port=2222)
        argv = r.argv("docker ps --format '{{json .}}' | head -1; echo $HOME")
        self.assertEqual(argv[0], "ssh")
        self.assertIn("BatchMode=yes", argv)
        self.assertIn("2222", argv)
        # options, then "--", then the destination, then ONE command string (nothing after the host
        # may look like an option: ssh would pass it to the Pi as part of the command)
        self.assertEqual(argv[-3:-1], ["--", "pi@10.0.0.2"])
        self.assertLess(argv.index("2222"), argv.index("--"))
        # the Pi's shell sees: <env> sh -c '<the exact command>'
        parts = shlex.split(argv[-1])
        self.assertEqual(parts[-3:], ["sh", "-c", "docker ps --format '{{json .}}' | head -1; echo $HOME"])

    def test_config_remote_command_cannot_block_picc(self):
        # a `RemoteCommand wsl ...` / RequestTTY in ~/.ssh/config made ssh refuse every read
        argv = SSHRunner("hermes-wsl", wsl="").argv("true")
        self.assertIn("RemoteCommand=none", argv)
        self.assertIn("RequestTTY=no", argv)
        self.assertLess(argv.index("RemoteCommand=none"), argv.index("--"))

    def test_windows_target_reads_through_wsl(self):
        r = SSHRunner("user@hermes", wsl="Debian")
        self.assertIn("WSL Debian", r.label)
        # cmd.exe only ever sees this fixed line; the command itself goes on stdin
        self.assertEqual(r.wsl_argv()[-3:], ["--", "user@hermes", "wsl -d Debian --cd ~ --exec sh -s"])
        self.assertEqual(SSHRunner("h", wsl="*").wsl_argv()[-1], "wsl --cd ~ --exec sh -s")
        with self.assertRaises(ValueError):
            SSHRunner("h", wsl="Debian & calc")

    def test_wsl_script_runs_the_command_with_its_own_stdin(self):
        import subprocess
        cmd = "cat; echo \"$LC_ALL\" '{{json .}}' $((2+3)) # comment\nexit 4"
        for inp, want in ((None, ""), ("a 'b' \"c\" $x\nlast", "a 'b' \"c\" $x\nlast")):
            script = SSHRunner.wsl_script(cmd, inp)
            # the rest of the script must not be readable by the command: a trailing line proves it
            p = subprocess.run(["sh", "-s"], input=script + "echo LEAKED\n", capture_output=True, text=True)
            self.assertEqual(p.returncode, 4)
            self.assertEqual(p.stdout, want + "C.UTF-8 {{json .}} 5\n")

    def test_detects_windows_from_its_shell(self):
        from unittest import mock
        for out, want in (("picc-2\n", ""), ("picc-$((1+1))\r\n", "*")):
            r = SSHRunner("h")
            with mock.patch("picc.remote._config_remote_command", return_value=""), \
                 mock.patch.object(r, "_exec", return_value=Result(0, out)):
                r._detect()
            self.assertEqual(r.wsl, want)
        r = SSHRunner("h")
        with mock.patch("picc.remote._config_remote_command", return_value="wsl -d Debian --cd ~"):
            r._detect()
        self.assertEqual(r.wsl, "Debian")
        r = SSHRunner("h")                       # SSH down: decide later, not now
        with mock.patch("picc.remote._config_remote_command", return_value=""), \
             mock.patch.object(r, "_exec", return_value=TIMEOUT):
            r._detect()
        self.assertIsNone(r.wsl)

    def test_ssh_problems(self):
        self.assertEqual(ssh_problem(OK), "")
        self.assertEqual(ssh_problem(Result(1, "", "docker: not found")), "")   # SSH worked, the command didn't
        self.assertEqual(ssh_problem(DENIED), "key refused")
        self.assertEqual(ssh_problem(TIMEOUT), "timed out")
        self.assertEqual(ssh_problem(Result(255, "", "Host key verification failed.")), "host key changed")


    def test_saved_host_follows_xdg_config_home(self):
        import os, tempfile
        from unittest import mock
        from picc.remote import configured_host
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(f"{d}/picc")
            open(f"{d}/picc/picc.env", "w").write("PICC_PI=pi@10.0.0.9\n")
            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": d, "PICC_PI": ""}):
                self.assertEqual(configured_host(), "pi@10.0.0.9")


class Diagnose(unittest.TestCase):
    r = SSHRunner("pi@10.0.0.2")

    def test_off(self):
        d = diagnose(self.r, {"ping": False, "port22": False, "ssh": TIMEOUT, "dns": False,
                              "Pi-hole admin page": False, "Jellyfin": False, "Plex": False})
        self.assertFalse(d.ssh_ok)
        self.assertIn("doesn't answer at all", d.verdict)
        self.assertTrue(any("10 seconds" in s for s in d.steps))
        self.assertTrue(any("1.1.1.1" in s for s in d.steps))

    def test_key(self):
        d = diagnose(self.r, {"ping": True, "port22": True, "ssh": DENIED, "dns": True,
                              "Pi-hole admin page": True, "Jellyfin": True, "Plex": True})
        self.assertIn("refuses", d.verdict)
        self.assertIn("ssh-copy-id pi@10.0.0.2", d.steps[0])

    def test_ssh_stuck_but_alive(self):
        d = diagnose(self.r, {"ping": True, "port22": False, "ssh": TIMEOUT, "dns": True,
                              "Pi-hole admin page": True, "Jellyfin": True, "Plex": True})
        self.assertIn("SSH doesn't answer", d.verdict)

    def test_up_but_dns_down(self):
        d = diagnose(self.r, {"ping": True, "port22": True, "ssh": OK, "dns": False,
                              "Pi-hole admin page": False, "Jellyfin": True, "Plex": True})
        self.assertTrue(d.ssh_ok)
        self.assertIn("Pi-hole", d.verdict)


class FlakyRemote:
    """An SSH runner whose Pi is down until .up is set."""
    host, connect_timeout, label = "pi@10.0.0.2", 1, "over SSH: pi@10.0.0.2"

    def __init__(self):
        self.up = False

    def run(self, cmd, timeout=15, input=None):
        return OK if self.up else TIMEOUT

    def resolve(self):
        return "127.0.0.1", 9


@unittest.skipUnless(HAVE_TEXTUAL, "textual not installed")
class Screen(unittest.IsolatedAsyncioTestCase):
    async def test_down_screen_shows_and_goes_away(self):
        import picc.remote as R
        remote = FlakyRemote()
        real = R.diagnose
        R.diagnose = lambda rn, probe=None: real(rn, {"ping": False, "port22": False, "ssh": rn.run("true"),
                                                      "dns": False, "Pi-hole admin page": False,
                                                      "Jellyfin": False, "Plex": False})
        try:
            app = CommandCenter(DemoSource(seed=1), refresh_s=60, remote=remote)
            async with app.run_test(size=(140, 45)) as pilot:
                await pilot.pause(0.6)
                self.assertIsInstance(app.screen, DownScreen)
                self.assertIn("doesn't answer", str(app.screen.query_one("#down-body").render()))
                remote.up = True
                await pilot.press("r")
                await pilot.pause(0.6)
                self.assertNotIsInstance(app.screen, DownScreen)
        finally:
            R.diagnose = real


if __name__ == "__main__":
    unittest.main()
