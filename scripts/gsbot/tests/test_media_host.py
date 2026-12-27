"""media_host.py and the modules that route through it (media on a second machine)."""
import importlib
import os
import shlex
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import media_host


def _load(**env):
    """media_host as if the bot had started with these settings."""
    with patch.dict(os.environ, env, clear=False):
        for k in ("MEDIA_HOST", "MEDIA_CONTAINERS", "MEDIA_REPO"):
            if k not in env:
                os.environ.pop(k, None)
        return importlib.reload(media_host)


class LocalByDefault(unittest.TestCase):
    """No MEDIA_HOST: exactly the commands the bot ran before."""

    def setUp(self):
        _load()

    def tearDown(self):
        _load()

    def test_everything_local(self):
        self.assertFalse(media_host.remote())
        self.assertEqual(media_host.docker_argv("plex"), ["docker"])
        self.assertEqual(media_host.docker_sh("plex"), "docker")
        self.assertEqual(media_host.wrap("df -h /storage"), "df -h /storage")
        self.assertEqual([label for label, _ in media_host.hosts()], ["Pi"])
        self.assertEqual(media_host.where("plex"), "Pi")


class MediaPc(unittest.TestCase):
    def setUp(self):
        _load(MEDIA_HOST="gsbot-media")

    def tearDown(self):
        _load()

    def test_containers_by_machine(self):
        self.assertTrue(media_host.remote())
        self.assertEqual(media_host.docker_argv("plex"), ["docker", "-H", "ssh://gsbot-media"])
        self.assertEqual(media_host.docker_argv("pihole"), ["docker"])         # stays on the Pi
        self.assertEqual(media_host.docker_argv("kagent-db"), ["docker"])
        self.assertEqual(media_host.docker_argv(media=True), ["docker", "-H", "ssh://gsbot-media"])
        self.assertEqual([label for label, _ in media_host.hosts()], ["Pi", "media PC"])

    def test_wrap_keeps_the_command_one_argument(self):
        cmd = "find '/storage/shows' -name \"*.mkv\" -printf '%T@|%p\\n'; echo $(id)"
        argv = shlex.split(media_host.wrap(cmd))
        self.assertEqual(argv[0], "ssh")
        self.assertEqual(argv[argv.index("--") - 1], "gsbot-media")
        self.assertEqual(argv[argv.index("--") + 1:], [cmd])                   # nothing split or expanded

    def test_custom_container_list(self):
        _load(MEDIA_HOST="gsbot-media", MEDIA_CONTAINERS="plex, jellyfin")
        self.assertTrue(media_host.on_media("jellyfin"))
        self.assertFalse(media_host.on_media("qbittorrent"))

    def test_write_file_quotes_the_path(self):
        with patch.object(media_host, "run", return_value=(0, "")) as run:
            self.assertTrue(media_host.write_file("/x/it's here/vpn.env", "A=1\n"))
        cmd = run.call_args.args[0]
        self.assertIn(shlex.quote("/x/it's here/vpn.env"), cmd)
        self.assertEqual(run.call_args.kwargs["stdin"], "A=1\n")


class BadHostIgnored(unittest.TestCase):
    def tearDown(self):
        _load()

    def test_option_or_shell_text_is_not_a_host(self):
        for bad in ("-oProxyCommand=touch /tmp/x", "a b", "x;rm -rf ~", "$(id)", "host`id`"):
            with self.subTest(bad=bad):
                _load(MEDIA_HOST=bad)
                self.assertFalse(media_host.remote())
                self.assertEqual(media_host.docker_argv("plex"), ["docker"])

    def test_alias_and_user_at_host_are_fine(self):
        for good in ("gsbot-media", "pi@192.168.1.4", "media.lan"):
            with self.subTest(good=good):
                self.assertTrue(_load(MEDIA_HOST=good).remote())


class RoutedModules(unittest.TestCase):
    def setUp(self):
        _load(MEDIA_HOST="gsbot-media")

    def tearDown(self):
        _load()

    def test_hermes_trash_checks_run_on_the_media_pc(self):
        import hermes
        ok = "/storage/shows/Show/.hermes-trash-20260101-Old"
        with patch.object(media_host, "run", return_value=(0, ok + "\n")) as run:
            self.assertTrue(hermes._safe_trash(ok))
            self.assertIn("readlink -f", run.call_args.args[0])
        with patch.object(media_host, "run", return_value=(0, "/elsewhere\n")):
            self.assertFalse(hermes._safe_trash(ok))                          # a symlink on the way
        with patch.object(media_host, "run") as run:
            self.assertFalse(hermes._safe_trash("/storage/shows/../etc/.hermes-trash-20260101-x"))
            self.assertFalse(hermes._safe_trash("/storage/shows/a/b/.hermes-trash-20260101-x"))
            self.assertFalse(hermes._safe_trash("/storage/shows/Show/not-trash"))
            run.assert_not_called()                                         # refused before asking

    def test_autodiag_mount_state_from_the_media_pc(self):
        import autodiag
        for out, rc, want in (("ok\n", 0, "ok"), ("dead\n", 0, "dead"), ("missing\n", 0, "missing"),
                              ("", 124, "dead"), ("garbage", 255, "missing")):
            with self.subTest(out=out, rc=rc), patch.object(media_host, "run", return_value=(rc, out)):
                self.assertEqual(autodiag._mount_state("/storage/shows"), want)

    def test_vpn_uses_the_media_pc_repo(self):
        import vpn
        with patch.object(media_host, "repo", return_value="/home/pi/homelab-as-code"), \
                patch.object(vpn, "_env", side_effect=lambda k, d="": d):
            self.assertEqual(vpn._vpn_env_path(), "/home/pi/homelab-as-code/qbittorrent/vpn.env")
            self.assertEqual(vpn._dk(), ["docker", "-H", "ssh://gsbot-media"])




class MediaHostRoutingRegressions(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        _load(MEDIA_HOST="gsbot-media")

    def tearDown(self):
        _load()

    def test_discover_library_reads_remote_directories(self):
        import discover

        with (
            patch.object(discover, "LIB_PATHS", ["/storage/movies"]),
            patch.object(media_host, "run", return_value=(0, "Dune (2021)\n")) as run,
            patch.object(discover.torrent2, "qbit_downloads", return_value=[]),
        ):
            titles = discover.library_titles()

        self.assertIn(discover._norm("Dune (2021)"), titles)
        self.assertIn("find /storage/movies", run.call_args.args[0])

    def test_autodiag_reports_remote_fstab_failure(self):
        import autodiag

        # Docker answers on both machines (containers are still checked when only drives fail)
        with patch.object(media_host, "read_file", return_value=None), \
             patch.object(autodiag, "inspect_all", return_value=[]):
            problems, counts, mounts, containers = autodiag.run_checks({})

        self.assertEqual(len(problems), 1)
        self.assertEqual(problems[0]["kind"], "host")
        self.assertIn("media PC diagnostics unavailable", problems[0]["title"])
        self.assertEqual((counts, mounts, containers), ({}, 0, 0))

    def test_container_list_keeps_machine_identity(self):
        import gsbot2

        hosts = [("Pi", ["docker"]), ("media PC", ["docker", "-H", "ssh://gsbot-media"])]
        with (
            patch.object(media_host, "hosts", return_value=hosts),
            patch.object(gsbot2, "run_command", side_effect=[
                "kometa|Up 2 hours|image-a|2 hours",
                "kometa|Up 1 hour|image-b|1 hour",
            ]),
        ):
            containers = gsbot2.list_containers()

        self.assertEqual([(c["host_id"], c["name"]) for c in containers],
                         [("pi", "kometa"), ("media", "kometa")])

    async def test_confirmed_restart_targets_the_selected_machine(self):
        import gsbot2

        query = SimpleNamespace(data="confirm:restart_media:kometa",
                                message=None, answer=AsyncMock())
        update = SimpleNamespace(callback_query=query, effective_chat=SimpleNamespace(id=1))
        context = SimpleNamespace(user_data={})
        with (
            patch.object(gsbot2, "run_command", return_value="ok") as run,
            patch.object(gsbot2, "edit_or_send_html", new_callable=AsyncMock),
        ):
            await gsbot2.on_button(update, context)

        self.assertEqual(run.call_args.args[0],
                         "docker -H ssh://gsbot-media restart kometa")


if __name__ == "__main__":
    unittest.main()
