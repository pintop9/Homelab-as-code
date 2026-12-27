"""Container reads from the Docker socket, and the one snapshot autodiag, Hermes and the Plex check share."""
import http.server
import json
import os
import socketserver
import tempfile
import threading
import unittest
from unittest import mock

import autodiag
import docker_api

CONTAINERS = {
    "aaa": {"Id": "aaa", "Name": "/sonarr", "RestartCount": 2,
            "State": {"Running": True, "Status": "running", "OOMKilled": False},
            "HostConfig": {"RestartPolicy": {"Name": "unless-stopped"}}},
    "bbb": {"Id": "bbb", "Name": "/plex", "RestartCount": 0,
            "State": {"Running": False, "Status": "exited", "OOMKilled": True},
            "HostConfig": {"RestartPolicy": {"Name": "unless-stopped"}}},
}


class _Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


class FakeDocker:
    """A Docker Engine on a unix socket that answers the two read calls the bot makes."""

    def __init__(self, listed=("aaa", "bbb")):
        self.listed = list(listed)
        self.requests = []
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "docker.sock")
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                fake.requests.append(self.path)
                if self.path == "/containers/json?all=1":
                    body = [{"Id": i} for i in fake.listed]
                elif self.path.startswith("/containers/") and self.path.endswith("/json"):
                    key = self.path.split("/")[2]
                    body = CONTAINERS.get(key) or next(
                        (c for c in CONTAINERS.values() if c["Name"] == "/" + key), None)
                    if body is None:
                        self.send_response(404)
                        self.end_headers()
                        return
                else:
                    self.send_response(400)
                    self.end_headers()
                    return
                data = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass

            def address_string(self):
                return "unix"

        self.server = _Server(self.path, Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        os.unlink(self.path)
        os.rmdir(self.dir)


class SocketReads(unittest.TestCase):
    def setUp(self):
        self.docker = FakeDocker(listed=("aaa", "bbb", "gone"))
        self.env = mock.patch.dict(os.environ, {"DOCKER_HOST": "unix://" + self.docker.path})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.docker.close()

    def test_every_container_with_full_inspect_data(self):
        cs = docker_api.inspect_all()
        self.assertEqual([c["Name"] for c in cs], ["/sonarr", "/plex"])  # "gone" was removed meanwhile
        self.assertTrue(cs[1]["State"]["OOMKilled"])

    def test_one_container_by_name(self):
        self.assertEqual(docker_api.inspect("sonarr")["RestartCount"], 2)
        self.assertIsNone(docker_api.inspect("nothere"))


class SocketUnavailable(unittest.TestCase):
    def test_missing_socket(self):
        with mock.patch.dict(os.environ, {"DOCKER_HOST": "unix:///nonexistent/docker.sock"}):
            with self.assertRaises(docker_api.Unavailable):
                docker_api.inspect_all()

    def test_remote_docker_host_is_left_to_the_cli(self):
        with mock.patch.dict(os.environ, {"DOCKER_HOST": "ssh://media"}):
            self.assertIsNone(docker_api.socket_path())
            with self.assertRaises(docker_api.Unavailable):
                docker_api.inspect("plex")

    def test_default_socket(self):
        env = dict(os.environ)
        env.pop("DOCKER_HOST", None)
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(docker_api.socket_path(), "/var/run/docker.sock")


class SharedSnapshot(unittest.TestCase):
    def setUp(self):
        autodiag.invalidate()
        self.addCleanup(autodiag.invalidate)
        self.hosts = mock.patch("media_host.hosts", return_value=[("Pi", ["docker"])])
        self.hosts.start()
        self.addCleanup(self.hosts.stop)

    def test_reads_are_shared_for_a_while(self):
        with mock.patch.object(docker_api, "inspect_all", return_value=[CONTAINERS["aaa"]]) as api, \
                mock.patch.object(autodiag, "_run") as cli:
            autodiag.inspect_all()
            autodiag.inspect_all()
            self.assertEqual(api.call_count, 1)
            autodiag.inspect_all(max_age=0)
            self.assertEqual(api.call_count, 2)
            autodiag.invalidate()
            autodiag.inspect_all()
            self.assertEqual(api.call_count, 3)
        cli.assert_not_called()

    def test_old_snapshot_is_read_again(self):
        with mock.patch.object(docker_api, "inspect_all", return_value=[]) as api, \
                mock.patch.object(autodiag.time, "monotonic", side_effect=[100.0, 130.0, 130.0]):
            autodiag.inspect_all()
            autodiag.inspect_all()  # 30 s later: older than SNAPSHOT_SECONDS
        self.assertEqual(api.call_count, 2)

    def test_falls_back_to_the_cli_without_socket_access(self):
        out = json.dumps([CONTAINERS["aaa"]])
        with mock.patch.object(docker_api, "inspect_all", side_effect=docker_api.Unavailable("denied")), \
                mock.patch.object(autodiag, "_run", side_effect=[(0, "sonarr"), (0, out)]) as cli:
            cs = autodiag.inspect_all()
        self.assertEqual([c["Name"] for c in cs], ["/sonarr"])
        self.assertEqual(cli.call_args_list[1].args[0], ["docker", "inspect", "sonarr"])

    def test_media_pc_still_goes_over_the_cli(self):
        self.hosts.stop()
        hosts = [("Pi", ["docker"]), ("media PC", ["docker", "-H", "ssh://media"])]
        out = json.dumps([CONTAINERS["bbb"]])
        with mock.patch("media_host.hosts", return_value=hosts), \
                mock.patch.object(docker_api, "inspect_all", return_value=[CONTAINERS["aaa"]]), \
                mock.patch.object(autodiag, "_run", side_effect=[(0, "plex"), (0, out)]) as cli:
            cs = autodiag.inspect_all()
        self.hosts.start()
        self.assertEqual([c["Name"] for c in cs], ["/sonarr", "/plex"])
        self.assertEqual(cli.call_args_list[0].args[0][:3], ["docker", "-H", "ssh://media"])

    def test_cli_failure_still_raises(self):
        with mock.patch.object(docker_api, "inspect_all", side_effect=docker_api.Unavailable("x")), \
                mock.patch.object(autodiag, "_run", return_value=(1, "daemon down")):
            with self.assertRaises(RuntimeError):
                autodiag.inspect_all()

    def test_restart_forgets_the_snapshot(self):
        autodiag._snap = (autodiag.time.monotonic(), [CONTAINERS["aaa"]])
        with mock.patch.object(autodiag, "_run", return_value=(0, "true")), \
                mock.patch.object(autodiag.time, "sleep"):
            autodiag.restart_container("sonarr")
        self.assertIsNone(autodiag._snap)


class Callers(unittest.TestCase):
    def setUp(self):
        autodiag.invalidate()
        self.addCleanup(autodiag.invalidate)

    def test_hermes_watch_reads_the_snapshot(self):
        import hermes
        with mock.patch.object(autodiag, "inspect_all", return_value=list(CONTAINERS.values())), \
                mock.patch.object(hermes, "_sh") as sh:
            rows = hermes._containers()
        sh.assert_not_called()
        self.assertEqual(rows, [("sonarr", 2, False, "running"), ("plex", 0, True, "exited")])

    def test_hermes_watch_with_docker_down(self):
        import hermes
        with mock.patch.object(autodiag, "inspect_all", side_effect=RuntimeError("down")):
            self.assertEqual(hermes._containers(), [])

    def test_plex_check_uses_the_socket(self):
        import gsbot2
        with mock.patch.object(autodiag, "container_state", return_value=(True, "bbb")), \
                mock.patch.object(gsbot2, "run_command") as cli:
            self.assertTrue(gsbot2.is_plex_up())
            self.assertEqual(gsbot2.plex_status(), (True, "bbb"))
        cli.assert_not_called()

    def test_plex_check_falls_back_to_the_cli(self):
        import gsbot2
        with mock.patch.object(autodiag, "container_state", return_value=None), \
                mock.patch.object(gsbot2, "run_command", return_value="false abc") as cli:
            self.assertFalse(gsbot2.is_plex_up())
        self.assertIn("inspect", cli.call_args.args[0])
        self.assertIn(".Id", cli.call_args.args[0])

    def test_plex_on_the_media_pc_uses_the_cli(self):
        import gsbot2
        with mock.patch("media_host.on_media", return_value=True), \
                mock.patch.object(autodiag, "container_state") as sock, \
                mock.patch.object(gsbot2, "run_command", return_value="true abc\n"):
            self.assertEqual(gsbot2.plex_status(), (True, "abc"))
        sock.assert_not_called()

    def test_plex_cli_answer_that_isnt_a_state_is_unknown(self):
        import gsbot2
        with mock.patch.object(autodiag, "container_state", return_value=None):
            for raw, want in (("[TIMEOUT]", (None, "")), ("", (None, "")), ("true", (True, ""))):
                with mock.patch.object(gsbot2, "run_command", return_value=raw):
                    self.assertEqual(gsbot2.plex_status(), want, raw)

    def test_container_running_from_the_socket(self):
        with mock.patch.object(docker_api, "inspect", return_value=CONTAINERS["bbb"]):
            self.assertFalse(autodiag.container_running("plex"))
        with mock.patch.object(docker_api, "inspect", return_value=None):
            self.assertFalse(autodiag.container_running("nothere"))
        with mock.patch.object(docker_api, "inspect", side_effect=docker_api.Unavailable("x")):
            self.assertIsNone(autodiag.container_running("plex"))


if __name__ == "__main__":
    unittest.main()
