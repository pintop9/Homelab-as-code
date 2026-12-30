"""/services and 📡 Status: is every service the bot uses up (availability.py)."""
import http.server
import os
import socket
import tempfile
import threading
import unittest
from unittest import mock

import availability as av


def _env(**kw):
    """A clean environment for build_probes / skipped_names."""
    keys = ["SONARR_URL", "RADARR_URL", "JACKETT_HOST", "QBIT_URL", "PLEX_URL", "JELLYFIN_URL",
            "DNS_GUARD_SERVER", "HERMES_URL", "HERMES_STATUS_URL", "LOCAL_AI_URL", "HERMES_OLLAMA_URL",
            "MEDIA_HOST", "TVMAZE_URL", "JACKETT_API_KEY", "TMDB_API_KEY", "ANTHROPIC_API_KEY",
            "CONTAINER_SCHEDULE", "AVAILABILITY_SKIP", "AVAIL_TIMEOUT"]
    env = {k: v for k, v in os.environ.items() if k not in keys}
    env.update(kw)
    return mock.patch.dict(os.environ, env, clear=True)


class SkipTests(unittest.TestCase):
    def test_kometa_and_scheduled_containers_are_left_out(self):
        with _env(CONTAINER_SCHEDULE="kometa=02:50-07:00; bazarr=01:00-08:00+18:00-20:00",
                  AVAILABILITY_SKIP="Watchtower, "):
            self.assertEqual(av.skipped_names(), {"kometa", "bazarr", "watchtower"})

    def test_kometa_is_left_out_even_with_the_scheduler_off(self):
        with _env(CONTAINER_SCHEDULE="off"):
            self.assertEqual(av.skipped_names(), {"kometa"})

    def test_default_schedule(self):
        with _env():
            self.assertEqual(av.skipped_names(), {"kometa"})


class ContainerTests(unittest.TestCase):
    def test_states(self):
        self.assertEqual(av.container_state("Up 3 days")[0], "up")
        self.assertEqual(av.container_state("Up 2 hours (healthy)")[0], "up")
        self.assertEqual(av.container_state("Up 2 hours (unhealthy)"), ("warn", "running but unhealthy"))
        self.assertEqual(av.container_state("Up 5 seconds (health: starting)")[0], "warn")
        self.assertEqual(av.container_state("Up 1 hour (Paused)")[0], "paused")
        self.assertEqual(av.container_state("Restarting (1) 4 seconds ago")[0], "down")
        self.assertEqual(av.container_state("Exited (137) 2 hours ago"),
                         ("down", "stopped 2 hours ago (exit code 137)"))

    def test_skipped_containers_never_show(self):
        cs = [{"name": "sonarr", "status": "Up 1 day", "host": "Pi"},
              {"name": "kometa", "status": "Exited (0) 5 hours ago", "host": "Pi"},
              {"name": "plex", "status": "Exited (1) 1 minute ago", "host": "media PC"}]
        got = av.container_results(cs, {"kometa"}, remote=True)
        self.assertEqual([(r["name"], r["state"]) for r in got],
                         [("Pi · sonarr", "up"), ("media PC · plex", "down")])

    def test_check_all_reports_left_out_names_that_exist(self):
        cs = [{"name": "kometa", "status": "Exited (0) 1 hour ago", "host": "Pi"}]
        with _env(), mock.patch.object(av, "build_probes", return_value=[]):
            results, left_out = av.check_all(cs)
        self.assertEqual(results, [])
        self.assertEqual(left_out, ["kometa"])

    def test_media_pc_apps_are_not_probed_at_the_pis_address(self):
        cs = [{"name": "plex", "status": "Up 1 day", "host": "media PC", "host_id": "media"},
              {"name": "sonarr", "status": "Up 1 day", "host": "Pi", "host_id": "pi"}]
        with _env(), mock.patch.object(av, "build_probes", return_value=[]) as bp:
            av.check_all(cs, remote=True)
        self.assertEqual(bp.call_args[0][0], {"sonarr"})

    def test_pi_docker_down_is_not_hidden_by_the_media_pc(self):
        cs = [{"name": "plex", "status": "Up 1 day", "host": "media PC", "host_id": "media"}]
        with _env(), mock.patch.object(av, "build_probes", return_value=[]):
            results, _ = av.check_all(cs, remote=True)
        self.assertIn(("Docker on the Pi", "down"), [(r["name"], r["state"]) for r in results])

    def test_no_containers_means_docker_is_down(self):
        with _env(), mock.patch.object(av, "build_probes", return_value=[]):
            results, _ = av.check_all([])
        self.assertEqual([(r["name"], r["state"]) for r in results], [("Docker", "down")])


class ProbeListTests(unittest.TestCase):
    def names(self, probes):
        return [(p["group"], p["name"]) for p in probes]

    def test_only_apps_whose_container_exists(self):
        with _env():
            probes = av.build_probes({"sonarr", "pihole"}, set(), offsite={})
        names = self.names(probes)
        self.assertIn(("pi", "Sonarr"), names)
        self.assertIn(("pi", "Pi-hole (DNS)"), names)
        self.assertNotIn(("pi", "Plex"), names)
        self.assertNotIn(("pi", "Radarr"), names)
        self.assertEqual([n for g, n in names if g == "pc"], [])
        self.assertEqual([n for g, n in names if g == "internet"], ["Telegram", "GitHub", "TVmaze"])

    def test_a_set_url_is_checked_even_without_its_container(self):
        with _env(PLEX_URL="http://10.0.0.5:32400/"):
            probes = av.build_probes(set(), set(), offsite={})
        self.assertIn({"group": "pi", "name": "Plex", "kind": "http", "target": "http://10.0.0.5:32400"},
                      probes)

    def test_skipped_app_is_not_probed(self):
        with _env():
            probes = av.build_probes({"plex"}, {"plex"}, offsite={})
        self.assertNotIn(("pi", "Plex"), self.names(probes))

    def test_pc_offsite_and_internet(self):
        with _env(HERMES_URL="http://10.0.0.2:8083", MEDIA_HOST="gsbot-media",
                  JACKETT_API_KEY="k" * 32, TMDB_API_KEY="t" * 32, ANTHROPIC_API_KEY="a" * 32):
            probes = av.build_probes(set(), set(), offsite={
                "OFFSITE_SSH_HOST": "box.offsite.example.com", "OFFSITE_SSH_PORT": "2222",
                "OFFSITE_QBIT_URL": "https://u.box.offsite.example.com/qbittorrent/"})
        by = {p["name"]: p for p in probes}
        self.assertEqual(by["Hermes status"]["target"], "http://10.0.0.2:8084")
        self.assertEqual(by["Ollama (local AI)"]["target"], "http://10.0.0.2:11434")
        self.assertEqual(by["Media PC (SSH)"]["kind"], "ssh_alias")
        self.assertEqual(by["Offsite box (SSH)"]["target"], ("box.offsite.example.com", 2222))
        self.assertEqual(by["Offsite box qBittorrent"]["target"], "https://u.box.offsite.example.com/qbittorrent")
        for name in ("PrivIndex (site)", "TMDb", "Anthropic"):
            self.assertEqual(by[name]["group"], "internet")
        # no key, token or password ever goes into a target
        for p in probes:
            self.assertNotIn("k" * 32, str(p["target"]))

    def test_hermes_status_off(self):
        with _env(HERMES_URL="http://10.0.0.2:8083", HERMES_STATUS_URL="off"):
            names = [p["name"] for p in av.build_probes(set(), set(), offsite={})]
        self.assertIn("Hermes", names)
        self.assertNotIn("Hermes status", names)

    def test_offsite_settings_reads_no_secret(self):
        with tempfile.NamedTemporaryFile("w", suffix=".env", delete=False) as f:
            f.write('OFFSITE_QBIT_URL="https://u.box/qb"  # its web UI\nOFFSITE_QBIT_PASS=hunter2\n'
                    "OFFSITE_SSH_HOST='box.offsite.example.com'   # the server\nOFFSITE_SSH_PORT=\n")
        try:
            got = av.offsite_settings(f.name)
        finally:
            os.unlink(f.name)
        self.assertEqual(got, {"OFFSITE_QBIT_URL": "https://u.box/qb", "OFFSITE_SSH_HOST": "box.offsite.example.com",
                               "OFFSITE_SSH_PORT": ""})
        self.assertEqual(av.offsite_settings("/nonexistent/offsite.env"), {})


# The Pi's CI runner may only reach 127.0.0.1 on TCP ports 47800-47899
# (scripts/ci/install-pi-runner.sh), so the test servers listen there.
CI_PORTS = range(47800, 47900)


def _bind_ci_port(make):
    """make(port) -> a bound server; the first free port in CI_PORTS."""
    last = None
    for port in CI_PORTS:
        try:
            return make(port)
        except OSError as e:
            last = e
    raise last


def _listening_socket(port):
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", port))
    except OSError:
        s.close()
        raise
    s.listen(1)
    return s


class _Handler(http.server.BaseHTTPRequestHandler):
    code = 200
    seen_headers: list = []

    def do_GET(self):  # noqa: N802
        _Handler.seen_headers.append(dict(self.headers))
        self.send_response(_Handler.code)
        self.end_headers()

    def log_message(self, *a):
        pass


class LiveProbeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = _bind_ci_port(lambda port: http.server.HTTPServer(("127.0.0.1", port), _Handler))
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def test_any_answer_below_500_is_up(self):
        for code in (200, 302, 401):
            _Handler.code = code
            state, _, ms = av.http_probe(f"http://127.0.0.1:{self.port}/web", 3)
            self.assertEqual(state, "up", code)
            self.assertIsNotNone(ms)
        self.assertNotIn("Authorization", _Handler.seen_headers[-1])

    def test_500_needs_a_look(self):
        _Handler.code = 503
        self.assertEqual(av.http_probe(f"http://127.0.0.1:{self.port}", 3)[:2],
                         ("warn", "answers, but with error 503"))
        _Handler.code = 200

    def test_closed_port_is_down(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        state, detail, _ = av.http_probe(f"http://127.0.0.1:{port}", 2)
        self.assertEqual(state, "down")
        self.assertTrue(detail)
        self.assertEqual(av.tcp_probe("127.0.0.1", port, 2)[0], "down")

    def test_bad_address(self):
        self.assertEqual(av.http_probe("ftp://x", 2)[0], "down")
        self.assertEqual(av.http_probe("", 2)[0], "down")

    def test_ssh_greeting(self):
        srv = _bind_ci_port(_listening_socket)
        port = srv.getsockname()[1]

        def serve():
            conn, _ = srv.accept()
            conn.sendall(b"SSH-2.0-OpenSSH_9.6\r\n")
            conn.close()
        threading.Thread(target=serve, daemon=True).start()
        try:
            self.assertEqual(av.tcp_probe("127.0.0.1", port, 3, expect=b"SSH-")[0], "up")
        finally:
            srv.close()

    def test_one_broken_check_never_hides_the_others(self):
        with mock.patch.object(av, "http_probe", side_effect=RuntimeError("boom")):
            got = av.run_probe({"group": "pi", "name": "Sonarr", "kind": "http", "target": "x"}, 1)
        self.assertEqual((got["state"], got["detail"]), ("down", "check failed: RuntimeError"))

    def test_check_all_puts_containers_and_probes_together(self):
        _Handler.code = 200
        real = av.http_probe
        cs = [{"name": "sonarr", "status": "Up 1 day", "host": "Pi"}]
        # the internet ones are answered here, so the test never goes online
        fake = lambda url, t: ("up", "", 5) if url.startswith("https://") else real(url, t)  # noqa: E731
        with _env(SONARR_URL=f"http://127.0.0.1:{self.port}", AVAIL_TIMEOUT="2"), \
                mock.patch.object(av, "offsite_settings", return_value={}), \
                mock.patch.object(av, "http_probe", side_effect=fake):
            results, _ = av.check_all(cs)
        names = {(r["group"], r["name"]): r["state"] for r in results}
        self.assertEqual(names[("docker", "sonarr")], "up")
        self.assertEqual(names[("pi", "Sonarr")], "up")
        self.assertEqual(names[("internet", "Telegram")], "up")


class RenderTests(unittest.TestCase):
    RESULTS = [
        {"group": "docker", "name": "sonarr", "state": "up", "detail": "", "ms": None},
        {"group": "docker", "name": "qbittorrent", "state": "paused", "detail": "paused", "ms": None},
        {"group": "pi", "name": "Plex", "state": "down", "detail": "refused (not running?)", "ms": None},
        {"group": "pi", "name": "Sonarr", "state": "up", "detail": "", "ms": 12},
        {"group": "offsite", "name": "Offsite box (SSH)", "state": "warn", "detail": "port open, but no SSH greeting",
         "ms": 40},
        {"group": "internet", "name": "Telegram", "state": "up", "detail": "", "ms": 80},
    ]

    def test_compact_lists_only_problems_worst_first(self):
        text = av.render_compact(self.RESULTS)
        lines = text.splitlines()
        self.assertIn("🟢 3 up · ⏸ 1 paused · 🟠 1 need a look · 🔴 1 down", lines[0])
        self.assertIn("Plex", lines[1])
        self.assertIn("Offsite box (SSH)", lines[2])
        self.assertIn("qbittorrent", lines[3])
        self.assertNotIn("Telegram", text)

    def test_full_has_every_group_and_the_left_out_line(self):
        text = av.render_full(self.RESULTS, ["kometa"], when="21:10")
        for part in ("🐳 Docker", "🏠 On the Pi", "📦 Offsite box", "🌍 Internet", "Sonarr <i>12 ms</i>",
                     "🔴 <b>Plex</b>: refused (not running?)", "kometa", "checked 21:10"):
            self.assertIn(part, text)
        self.assertNotIn("🖥 PC", text)
        self.assertLess(len(text), 4000)

    def test_names_are_escaped(self):
        text = av.render_compact([{"group": "docker", "name": "<b>x", "state": "down",
                                   "detail": "a<b", "ms": None}])
        self.assertIn("&lt;b&gt;x", text)
        self.assertIn("a&lt;b", text)



class HermesStatusHelper(unittest.TestCase):
    def _r(self, name, state):
        return {"group": "pc", "name": name, "state": state, "detail": "no answer in 4 s", "ms": None}

    def test_helper_down_while_hermes_up_is_a_warning(self):
        res = [self._r("Hermes", "up"), self._r("Hermes status", "down")]
        av.soften_hermes_status(res)
        self.assertEqual(res[1]["state"], "warn")
        self.assertIn("Hermes itself answers", res[1]["detail"])

    def test_both_down_stays_down(self):
        res = [self._r("Hermes", "down"), self._r("Hermes status", "down")]
        av.soften_hermes_status(res)
        self.assertEqual(res[1]["state"], "down")

if __name__ == "__main__":
    unittest.main()
