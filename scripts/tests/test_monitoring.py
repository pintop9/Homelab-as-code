"""Monitoring (role monitoring): the container exporter, the scrape list and the dashboard.

The exporter (monitoring/docker-stats/exporter.py) runs inside a container on the Pi; here
its pure parts are tested against Docker API answers shaped like the real ones.
"""
import importlib.util
import json
import re
import socketserver
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
MON = ROOT / "monitoring"

spec = importlib.util.spec_from_file_location("pi_docker_stats", MON / "docker-stats" / "exporter.py")
exporter = importlib.util.module_from_spec(spec)
spec.loader.exec_module(exporter)

spec_ci = importlib.util.spec_from_file_location("pi_ci_runners", MON / "ci-runners" / "exporter.py")
ci_exporter = importlib.util.module_from_spec(spec_ci)
spec_ci.loader.exec_module(ci_exporter)

spec_sb = importlib.util.spec_from_file_location("pi_offsite", MON / "offsite" / "exporter.py")
sb_exporter = importlib.util.module_from_spec(spec_sb)
spec_sb.loader.exec_module(sb_exporter)

spec_up = importlib.util.spec_from_file_location("pi_uplink", MON / "uplink" / "exporter.py")
up_exporter = importlib.util.module_from_spec(spec_up)
spec_up.loader.exec_module(up_exporter)

# The Pi check runs without PyYAML: read compose with the same line parser as the hardening test
_h = importlib.util.spec_from_file_location("pi_hardening", Path(__file__).with_name("test_compose_hardening.py"))
hardening = importlib.util.module_from_spec(_h)
_h.loader.exec_module(hardening)
COMPOSE = (ROOT / "docker-compose.yml").read_text()
SERVICES = hardening.services(COMPOSE)


def svc(name: str) -> str:
    return "\n".join(SERVICES[name])

CONTAINERS = [
    {"Id": "aaa", "Names": ["/sonarr"], "State": "running", "Status": "Up 2 hours (healthy)"},
    {"Id": "bbb", "Names": ["/plex"], "State": "running", "Status": "Up 5 minutes (health: starting)"},
    {"Id": "ccc", "Names": ["/kometa"], "State": "exited", "Status": "Exited (0) 3 hours ago"},
    {"Id": "ddd", "Names": ["/cloudflared"], "State": "running", "Status": "Up 1 day"},
]
STATS = {
    "aaa": {"memory_stats": {"usage": 300_000_000, "limit": 805_306_368, "stats": {"inactive_file": 100_000_000}},
            "cpu_stats": {"cpu_usage": {"total_usage": 12_500_000_000}},
            "networks": {"eth0": {"rx_bytes": 10, "tx_bytes": 20}, "eth1": {"rx_bytes": 5, "tx_bytes": 1}}},
    "bbb": {"memory_stats": {"usage": 50, "limit": 100, "stats": {}},       # host network: no "networks"
            "cpu_stats": {"cpu_usage": {"total_usage": 1_000_000_000}}},
}
INSPECT = {"aaa": {"RestartCount": 0}, "bbb": {"RestartCount": 3}, "ccc": {"RestartCount": 0}}


def samples(text):
    """{(metric, frozenset(labels)): value} from Prometheus text."""
    out = {}
    for ln in text.splitlines():
        if ln.startswith("#") or not ln:
            continue
        m = re.fullmatch(r'(\w+)(?:\{(.*)\})? (\S+)', ln)
        assert m, ln
        labels = frozenset(re.findall(r'(\w+)="((?:[^"\\]|\\.)*)"', m.group(2) or ""))
        out[(m.group(1), labels)] = float(m.group(3))
    return out


class ExporterTest(unittest.TestCase):
    def setUp(self):
        self.text = exporter.render(CONTAINERS, STATS, INSPECT, 0.42)
        self.s = samples(self.text)

    def v(self, metric, **labels):
        return self.s[(metric, frozenset(labels.items()))]

    def test_health_states(self):
        self.assertEqual(exporter.health_of("Up 2 hours (healthy)"), "healthy")
        self.assertEqual(exporter.health_of("Up 1 minute (unhealthy)"), "unhealthy")
        self.assertEqual(exporter.health_of("Up 5 seconds (health: starting)"), "starting")
        self.assertEqual(exporter.health_of("Up 1 day"), "none")
        self.assertEqual(exporter.health_of(""), "none")
        self.assertEqual(self.v("pi_container_health", name="plex", state="starting"), 1)

    def test_running_and_stopped(self):
        self.assertEqual(self.v("pi_container_up", name="sonarr"), 1)
        self.assertEqual(self.v("pi_container_up", name="kometa"), 0)
        self.assertNotIn(("pi_container_memory_bytes", frozenset({("name", "kometa")})), self.s)

    def test_memory_like_docker_stats(self):
        self.assertEqual(self.v("pi_container_memory_bytes", name="sonarr"), 200_000_000)   # page cache left out
        self.assertEqual(self.v("pi_container_memory_limit_bytes", name="sonarr"), 805_306_368)
        self.assertEqual(exporter.memory_used({"usage": 10, "stats": {"total_inactive_file": 4}}), 6)  # cgroup v1

    def test_cpu_network_restarts(self):
        self.assertEqual(self.v("pi_container_cpu_seconds_total", name="sonarr"), 12.5)
        self.assertEqual(self.v("pi_container_network_receive_bytes_total", name="sonarr"), 15)
        self.assertEqual(self.v("pi_container_network_transmit_bytes_total", name="sonarr"), 21)
        self.assertNotIn(("pi_container_network_receive_bytes_total", frozenset({("name", "plex")})), self.s)
        self.assertEqual(self.v("pi_container_restarts_total", name="plex"), 3)
        # running, but stats and inspect missed (it went away mid-scrape): still listed as up
        self.assertEqual(self.v("pi_container_up", name="cloudflared"), 1)

    def test_every_metric_has_help_and_type(self):
        for name, (typ, _) in exporter.METRICS.items():
            self.assertIn(f"# TYPE {name} {typ}", self.text)
        self.assertEqual(self.v("pi_docker_stats_up"), 1)

    def test_docker_unreachable(self):
        s = samples(exporter.render([], {}, {}, 0.1, up=False))
        self.assertEqual(s[("pi_docker_stats_up", frozenset())], 0)

    def test_label_escaping(self):
        self.assertEqual(exporter.esc('a"b\\c'), 'a\\"b\\\\c')


class DashboardTest(unittest.TestCase):
    def setUp(self):
        self.dash = json.loads((MON / "grafana/dashboards/pi.json").read_text())
        self.exprs = [t["expr"] for p in self.dash["panels"] for t in p.get("targets", [])]

    def test_data_source_matches_provisioning(self):
        ds = (MON / "grafana/provisioning/datasources/victoriametrics.yml").read_text()
        uid = re.search(r"^\s+uid:\s*(\S+)", ds, re.M).group(1)
        for p in self.dash["panels"]:
            if p["type"] != "row":
                self.assertEqual(p["datasource"]["uid"], uid, p["title"])

    def test_pi_metrics_exist_in_the_exporter_or_dora(self):
        used = {m for e in self.exprs for m in re.findall(r"\bpi_\w+", e)}
        self.assertTrue(used)
        dora = set(re.findall(r'metric\("(pi_\w+)"', (ROOT / "scripts" / "dora.py").read_text()))
        self.assertGreaterEqual(len(dora), 5)
        self.assertEqual(sorted(used - set(exporter.METRICS) - dora), [])

    def test_panel_ids_unique_and_layout_sane(self):
        ids = [p["id"] for p in self.dash["panels"]]
        self.assertEqual(len(ids), len(set(ids)))
        for p in self.dash["panels"]:
            g = p["gridPos"]
            self.assertLessEqual(g["x"] + g["w"], 24, p["title"])

    def test_monitoring_cost_panels_name_every_monitoring_container(self):
        mon = {n for n in SERVICES if 'profiles: ["monitoring"]' in svc(n)}
        self.assertGreaterEqual(len(mon), 5)
        cost = [e for e in self.exprs if "victoriametrics|" in e]
        self.assertTrue(cost)
        for e in cost:
            names = set(re.search(r'name=~"([^"]+)"', e).group(1).split("|"))
            self.assertEqual(names, mon, e)

    def test_every_dashboard_shows_home_time(self):
        for f in sorted((MON / "grafana/dashboards").glob("*.json")):
            self.assertEqual(json.loads(f.read_text())["timezone"], "Etc/UTC", f.name)
        self.assertIn("- GF_DATE_FORMATS_DEFAULT_TIMEZONE=Etc/UTC", (ROOT / "docker-compose.yml").read_text())

    def test_home_dashboard_path_is_mounted(self):
        g = svc("grafana")
        home = re.search(r"GF_DASHBOARDS_DEFAULT_HOME_DASHBOARD_PATH=(\S+)", g).group(1)
        mount = re.search(r"- \./monitoring/grafana/dashboards:(\S+?):ro", g).group(1)
        self.assertTrue(home.startswith(mount + "/"))
        self.assertTrue((MON / "grafana/dashboards" / Path(home).name).exists())


class OffsiteDashboardTest(unittest.TestCase):
    def setUp(self):
        self.dash = json.loads((MON / "grafana/dashboards/offsite.json").read_text())
        self.exprs = [t["expr"] for p in self.dash["panels"] for t in p.get("targets", [])]

    def test_data_source_matches_provisioning(self):
        ds = (MON / "grafana/provisioning/datasources/victoriametrics.yml").read_text()
        uid = re.search(r"^\s+uid:\s*(\S+)", ds, re.M).group(1)
        for p in self.dash["panels"]:
            if p["type"] != "row":
                self.assertEqual(p["datasource"]["uid"], uid, p["title"])

    def test_offsite_metrics_exist_in_the_exporter(self):
        used = {m for e in self.exprs for m in re.findall(r"\bpi_\w+", e)}
        self.assertTrue(used)
        self.assertEqual(sorted(used - set(sb_exporter.METRICS) - {"pi_offsite_last_sync_timestamp_seconds"}), [])

    def test_exporter_metrics_are_all_used_or_documented(self):
        used = {m for e in self.exprs for m in re.findall(r"\bpi_\w+", e)}
        # pi_offsite_up: shown implicitly via pi_offsite_state_age_seconds (exporter sets it to 0 on failure)
        # pi_offsite_error_age_seconds: secondary; dashboard shows pi_offsite_error which is enough
        # pi_offsite_last/avg/total_copy_seconds: only present after the first timed copy lands
        skip = {"pi_offsite_up", "pi_offsite_error_age_seconds",
                "pi_offsite_last_copy_seconds", "pi_offsite_avg_copy_seconds",
                "pi_offsite_total_copy_seconds"}
        self.assertEqual(sorted(set(sb_exporter.METRICS) - used - skip), [])

    def test_exporter_survives_bad_numbers_in_state(self):
        # a hand-edited or half-written state.json must not break the whole scrape
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "state.json"
            f.write_text(json.dumps({"synced": {
                "a": {"at": "soon", "copy_seconds": "slow", "size": 1},
                "b": {"at": 100, "copy_seconds": 5},
                "c": {"at": 200, "copy_seconds": 7},
            }}))
            out = sb_exporter.render(str(f))
        self.assertIn("pi_offsite_up 1", out)
        self.assertIn("pi_offsite_last_copy_seconds 7.0", out)
        self.assertIn("pi_offsite_total_copy_seconds 12.0", out)

    def test_panel_ids_unique_and_layout_sane(self):
        ids = [p["id"] for p in self.dash["panels"]]
        self.assertEqual(len(ids), len(set(ids)))
        for p in self.dash["panels"]:
            g = p["gridPos"]
            self.assertLessEqual(g["x"] + g["w"], 24, p["title"])

    def test_pi_dashboard_links_here_and_back(self):
        pi = json.loads((MON / "grafana/dashboards/pi.json").read_text())
        links = {l["url"] for l in pi.get("links", [])}
        self.assertIn(f"/d/{self.dash['uid']}", links)
        back = {l["url"] for l in self.dash.get("links", [])}
        self.assertIn("/d/pi-overview", back)


def uplink_round(**kw):
    """One probe round as the uplink exporter records it: everything fine unless told otherwise."""
    r = {"at": 1000.0, "router_host": "192.0.2.1", "router": True, "router_seconds": 0.001,
         "targets": [{"target": "1.1.1.1:443", "ok": True, "seconds": 0.005},
                     {"target": "8.8.8.8:443", "ok": True, "seconds": 0.006}],
         "dns": True, "dns_seconds": 0.05, "tunnel": 4, "public": True, "public_seconds": 0.2,
         "public_status": 200, "segs_out": 1000, "segs_again": 0, "retrans_ratio": 0.0}
    r.update(kw)
    return r


class UplinkExporterTest(unittest.TestCase):
    """monitoring/uplink/exporter.py: what state a probe round means, and what a scrape shows."""

    def bad_targets(self, *oks, seconds=0.005):
        return [{"target": f"t{i}", "ok": ok, "seconds": seconds} for i, ok in enumerate(oks)]

    def test_states_worst_first(self):
        c = up_exporter.classify
        self.assertEqual(c(uplink_round()), "ok")
        self.assertEqual(c(uplink_round(router=False, targets=self.bad_targets(False, False), dns=False)), "router")
        self.assertEqual(c(uplink_round(targets=self.bad_targets(False, False), dns=False, public=False)), "internet")
        self.assertEqual(c(uplink_round(dns=False, public=False)), "dns")
        self.assertEqual(c(uplink_round(tunnel=0, public=False)), "tunnel")
        self.assertEqual(c(uplink_round(public=False)), "public")

    def test_a_lossy_line_is_degraded_not_ok(self):
        c = up_exporter.classify
        self.assertEqual(c(uplink_round(targets=self.bad_targets(True, False))), "degraded")       # one probe lost
        self.assertEqual(c(uplink_round(targets=self.bad_targets(True, True, seconds=1.02))), "degraded")  # SYN sent twice
        self.assertEqual(c(uplink_round(retrans_ratio=0.2)), "degraded")                            # 2026-12-23: 10-39%
        self.assertEqual(c(uplink_round(retrans_ratio=0.004)), "ok")
        self.assertEqual(c(uplink_round(retrans_ratio=None)), "ok")                                 # too little traffic to say

    def test_what_is_not_there_is_not_a_failure(self):
        r = uplink_round()
        for key in ("router", "dns", "tunnel", "public"):       # no gateway found, checks switched off, no cloudflared
            r.pop(key)
        self.assertEqual(up_exporter.classify(r), "ok")

    def test_ratios_over_the_window(self):
        rounds = [uplink_round(segs_out=500, segs_again=50), uplink_round(targets=self.bad_targets(True, False),
                                                                          segs_out=500, segs_again=150)]
        answered, again = up_exporter.ratios(rounds)
        self.assertAlmostEqual(answered, 0.75)
        self.assertAlmostEqual(again, 0.2)
        self.assertEqual(up_exporter.ratios([uplink_round(segs_out=10, segs_again=5)])[1], None)    # 10 segments prove nothing

    def test_gateway_and_counters_are_read_from_proc_text(self):
        route = ("Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\n"
                 "eth0\t0064660A\t00000000\t0001\t0\t0\t100\t00FFFFFF\n"
                 "eth0\t00000000\t0101A8C0\t0003\t0\t0\t100\t00000000\n")
        self.assertEqual(up_exporter.default_gateway(route), "192.168.1.1")
        self.assertEqual(up_exporter.default_gateway("Iface\n"), "")
        snmp = "Ip: a b\nIp: 1 2\nTcp: RtoAlgorithm OutSegs RetransSegs\nTcp: 1 9000 45\n"
        self.assertEqual(up_exporter.tcp_counters(snmp), (9000, 45))
        self.assertIsNone(up_exporter.tcp_counters("Udp: x\n"))

    def test_refused_counts_as_answered_and_silence_does_not(self):
        import socket
        with mock.patch.object(socket, "create_connection", side_effect=ConnectionRefusedError):
            self.assertTrue(up_exporter.tcp_reach("192.0.2.1", 80, 1)[0])
        with mock.patch.object(socket, "create_connection", side_effect=TimeoutError):
            self.assertFalse(up_exporter.tcp_reach("192.0.2.1", 80, 1)[0])

    def test_dns_no_such_name_is_an_answer(self):
        import socket
        with mock.patch.object(socket, "getaddrinfo", side_effect=socket.gaierror(socket.EAI_NONAME, "x")):
            self.assertTrue(up_exporter.probe_dns("example.org", 2)[0])
        with mock.patch.object(socket, "getaddrinfo", side_effect=socket.gaierror(socket.EAI_AGAIN, "x")):
            self.assertFalse(up_exporter.probe_dns("example.org", 2)[0])

    def test_monitor_tracks_since_when(self):
        m = up_exporter.Monitor()
        m.record(uplink_round(at=1000.0))
        m.record(uplink_round(at=1030.0))
        m.record(uplink_round(at=1060.0, targets=self.bad_targets(False, False)))
        m.record(uplink_round(at=1090.0, targets=self.bad_targets(False, False)))
        st = m.status()
        self.assertEqual((st["state"], st["since"]), ("internet", 1060))
        self.assertEqual([h["state"] for h in st["history"]], ["ok", "ok", "internet", "internet"])

    def test_scrape_text(self):
        m = up_exporter.Monitor()
        m.record(uplink_round(at=time.time(), tunnel=0, public=False))
        s = samples(up_exporter.render(m.status()))
        self.assertEqual(s[("pi_uplink_up", frozenset())], 1)
        self.assertEqual(s[("pi_uplink_state", frozenset({("state", "tunnel")}))], 1)
        self.assertEqual(s[("pi_uplink_state", frozenset({("state", "ok")}))], 0)
        self.assertEqual(s[("pi_uplink_tunnel_connections", frozenset())], 0)
        self.assertEqual(s[("pi_uplink_public_ok", frozenset())], 0)
        self.assertEqual(s[("pi_uplink_probe_ok", frozenset({("target", "1.1.1.1:443"), ("kind", "internet")}))], 1)
        for name, (typ, _) in up_exporter.METRICS.items():
            self.assertIn(f"# TYPE {name} {typ}", up_exporter.render(m.status()))

    def test_before_the_first_round(self):
        s = samples(up_exporter.render(up_exporter.Monitor().status()))
        self.assertEqual(s, {("pi_uplink_up", frozenset()): 0})


class UplinkDashboardTest(unittest.TestCase):
    def setUp(self):
        self.dash = json.loads((MON / "grafana/dashboards/uplink.json").read_text())
        self.exprs = [t["expr"] for p in self.dash["panels"] for t in p.get("targets", [])]

    def test_data_source_matches_provisioning(self):
        ds = (MON / "grafana/provisioning/datasources/victoriametrics.yml").read_text()
        uid = re.search(r"^\s+uid:\s*(\S+)", ds, re.M).group(1)
        for p in self.dash["panels"]:
            if p["type"] != "row":
                self.assertEqual(p["datasource"]["uid"], uid, p["title"])

    def test_uplink_metrics_exist_in_the_exporter_and_all_are_shown(self):
        used = {m for e in self.exprs for m in re.findall(r"\bpi_\w+", e)}
        self.assertEqual(sorted(used - set(up_exporter.METRICS)), [])
        # pi_uplink_up: covered by the collector-down alert; the timestamp is for the bot
        self.assertEqual(sorted(set(up_exporter.METRICS) - used - {"pi_uplink_up", "pi_uplink_last_probe_timestamp_seconds"}), [])

    def test_panel_ids_unique_and_layout_sane(self):
        ids = [p["id"] for p in self.dash["panels"]]
        self.assertEqual(len(ids), len(set(ids)))
        for p in self.dash["panels"]:
            g = p["gridPos"]
            self.assertLessEqual(g["x"] + g["w"], 24, p["title"])

    def test_pi_dashboard_links_here_and_back(self):
        pi = json.loads((MON / "grafana/dashboards/pi.json").read_text())
        self.assertIn(f"/d/{self.dash['uid']}", {l["url"] for l in pi.get("links", [])})
        self.assertIn("/d/pi-overview", {l["url"] for l in self.dash.get("links", [])})


class DoraWiringTest(unittest.TestCase):
    """pi-deploy.sh writes .deploys/dora.prom; node-exporter's textfile collector reads that folder."""

    def test_node_exporter_reads_the_folder_pi_deploy_writes(self):
        ne = svc("node-exporter")
        d = re.search(r"--collector\.textfile\.directory=(\S+)", ne).group(1)
        self.assertIn(f"- ./.deploys:{d}:ro", ne)
        deploy = (ROOT / "scripts" / "pi-deploy.sh").read_text()
        self.assertIn('DORA_DIR="$DIR/.deploys"', deploy)
        self.assertIn('mkdir -p "$DIR/.deploys"', deploy)
        # a .deploys that Docker made as root is taken back before anything records into it
        self.assertIn('[[ -w "$DIR/.deploys" ]] || $SUDO chown "$(id -u):$(id -g)" "$DIR/.deploys"', deploy)
        self.assertLess(deploy.index('chown "$(id -u):$(id -g)" "$DIR/.deploys"'), deploy.index('"${COMPOSE[@]}" up'))
        self.assertIn('run mkdir -p "$REPO/.deploys"', (ROOT / "install.sh").read_text())   # through run: --dry-run makes nothing
        # the bot's "Turn on monitoring" root step starts node-exporter too
        self.assertIn('mkdir -p "$REPO/.deploys" && chown "$OWNER":',
                      (ROOT / "scripts/install-monitoring.sh").read_text())
        self.assertIn(".deploys/", (ROOT / ".gitignore").read_text().splitlines())

    def test_pi_deploy_records_every_outcome(self):
        deploy = (ROOT / "scripts" / "pi-deploy.sh").read_text()
        self.assertEqual(deploy.count("dora record --result rolled_back"), 2)   # bot compile, health check
        self.assertEqual(deploy.count("dora record --result ok"), 1)
        # a failed health check that nothing rolled back is recorded as a failure, not as ok
        self.assertRegex(deploy, r'if \[\[ -n "\$HEALTH_FAILED" \]\]; then dora record --result unhealthy')
        self.assertIn("dora_metrics", deploy.split("already up to date")[0])


class FakeDocker(BaseHTTPRequestHandler):
    """A few Docker answers on a unix socket."""
    release = threading.Event()        # what a stuck answer waits for

    def do_GET(self):
        self.server.seen.append(self.path)
        if self.path == "/slow":
            self.release.wait(30)
            return
        body = {"/containers/json?all=1": b'[{"Id": "aaa", "Names": ["/sonarr"], "State": "running", "Status": "Up 1 day"}]',
                "/containers/aaa/stats?stream=false&one-shot=true": b'{"memory_stats": {"usage": 50, "limit": 100}}',
                "/containers/aaa/json": b'{"RestartCount": 2}'}.get(self.path)
        self.send_response(200 if body else 403)
        body = body or b'{"message": "no"}'
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


class UnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


class UnixSocketTest(unittest.TestCase):
    """docker-stats asks Docker over the proxy's unix socket."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = tmp.name + "/docker.sock"
        self.server = UnixServer(self.path, FakeDocker)
        self.server.seen = []
        FakeDocker.release.clear()
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(FakeDocker.release.set)
        p = mock.patch.object(exporter, "DOCKER", "unix://" + self.path)
        p.start()
        self.addCleanup(p.stop)

    def test_a_scrape_asks_for_the_list_then_each_container(self):
        text = exporter.collect()
        self.assertEqual(self.server.seen, ["/containers/json?all=1", "/containers/aaa/stats?stream=false&one-shot=true",
                                            "/containers/aaa/json"])
        for line in ("pi_docker_stats_up 1", 'pi_container_up{name="sonarr"} 1',
                     'pi_container_memory_bytes{name="sonarr"} 50', 'pi_container_restarts_total{name="sonarr"} 2'):
            self.assertIn(line, text.splitlines())

    def test_a_refused_request_is_an_error_not_an_answer(self):
        with self.assertRaisesRegex(OSError, "403"):
            exporter.get("/images/json")

    def test_a_stuck_answer_times_out(self):
        with mock.patch.object(exporter, "TIMEOUT", 0.2), self.assertRaises(TimeoutError):
            exporter.get("/slow")

    def test_no_socket_means_down_not_a_crash(self):
        with mock.patch.object(exporter, "DOCKER", "unix://" + self.path + ".gone"):
            self.assertIn("pi_docker_stats_up 0", exporter.collect().splitlines())

    def test_compose_points_it_at_the_shared_socket(self):
        self.assertIn("- DOCKER_HOST=unix:///docker-ro/docker.sock", svc("docker-stats"))


class ScrapeTest(unittest.TestCase):
    def test_targets_answer_where_compose_puts_them(self):
        targets = set(re.findall(r'"(\d+\.\d+\.\d+\.\d+:\d+)"', (MON / "victoriametrics/scrape.yml").read_text()))
        self.assertEqual(targets, {"127.0.0.1:9100", "127.0.0.1:9101", "127.0.0.1:9102", "127.0.0.1:9103", "127.0.0.1:9104",
                                   "127.0.0.1:3000"})
        self.assertIn("LISTEN=127.0.0.1:9104", svc("uplink-exporter"))
        self.assertIn("network_mode: host", svc("uplink-exporter"))
        self.assertIn("--web.listen-address=127.0.0.1:9100", svc("node-exporter"))
        self.assertIn("- 127.0.0.1:9101:9101", svc("docker-stats"))
        self.assertIn("- 127.0.0.1:9103:9103", svc("offsite-exporter"))
        self.assertIn("GF_SERVER_HTTP_PORT=3000", svc("grafana"))
        self.assertIn("-httpListenAddr=127.0.0.1:8428", svc("victoriametrics"))
        self.assertIn("url: http://127.0.0.1:8428",
                      (MON / "grafana/provisioning/datasources/victoriametrics.yml").read_text())


if __name__ == "__main__":
    unittest.main()


class TurnOnStepTest(unittest.TestCase):
    """The bot's root step turns the role on: its row and script must match what install.sh does."""

    def test_root_step_row_runs_the_installer(self):
        rows = [ln.split("\t") for ln in (ROOT / "scripts" / "steps" / "steps.tsv").read_text().splitlines()
                if ln.strip() and not ln.startswith("#")]
        row = next(r for r in rows if r[0] == "pi-monitoring")
        self.assertEqual(row[1], "pi")
        self.assertEqual(row[4], "scripts/install-monitoring.sh")
        self.assertTrue(re.search(row[2], "scripts/install-monitoring.sh"), "asked after the merge that adds it")

    def test_installer_sets_the_role_and_password_and_starts_only_monitoring(self):
        sh = (ROOT / "scripts" / "install-monitoring.sh").read_text()
        for needed in ("PI_ROLES", "COMPOSE_PROFILES", "GRAFANA_ADMIN_PASSWORD", "--remove",
                       '"monitoring" in (svc.get("profiles")', 'docker compose up -d "${SVCS[@]}"'):
            self.assertIn(needed, sh)
        self.assertNotRegex(sh, r"echo[^\n]*\$\(env_get[^)]*GRAFANA_ADMIN_PASSWORD", "never prints the password")

    def test_data_folders_of_uid_1000_services_are_made_for_them(self):
        # Docker makes a missing bind source as root: a 1000:1000 service couldn't write to it
        need = set()
        for name, lines in hardening.services(COMPOSE).items():
            if not any('profiles: ["monitoring"]' in ln for ln in lines):
                continue
            if not any(re.search(r'user:\s*"1000:1000"', ln) for ln in lines):
                continue
            for v in hardening.volumes(lines):
                src = v.split(":")[0]
                if src.startswith("/mnt/"):
                    need.add(src)
        self.assertTrue(need)
        for f in ("install.sh", "scripts/install-monitoring.sh"):
            text = (ROOT / f).read_text()
            for d in sorted(need):
                with self.subTest(script=f, folder=d):
                    self.assertIn(d, text)
                    self.assertIn("chown 1000:1000", text)


class AlertingTest(unittest.TestCase):
    """Grafana's alert rules and Telegram contact point (monitoring/grafana/provisioning/alerting/).

    Read with regexes: the Pi check runs without PyYAML. A real Grafana 13.4 loaded these files
    when they were written; its failures this guards against are the ones that stop Grafana from
    starting (an empty bot token) or leave a rule that can never fire.
    """
    ALERTING = MON / "grafana/provisioning/alerting"

    def setUp(self):
        self.rules_text = (self.ALERTING / "rules.yml").read_text()
        self.tg_text = (self.ALERTING / "telegram.yml").read_text()
        self.rules = re.split(r"\n      - uid: ", self.rules_text)[1:]

    def field(self, rule, name):
        m = re.search(rf"^\s+{name}: (.+)$", rule, re.M)
        return m.group(1).strip() if m else None

    def test_rules_are_complete(self):
        self.assertGreaterEqual(len(self.rules), 5)
        uids = [r.split("\n", 1)[0].strip() for r in self.rules]
        self.assertEqual(len(uids), len(set(uids)), "rule uids must be unique")
        for uid, r in zip(uids, self.rules):
            with self.subTest(rule=uid):
                self.assertTrue(uid.startswith("pi-"))
                self.assertEqual(self.field(r, "condition"), "C")
                self.assertIn(self.field(r, "for"), {"2m", "5m", "10m", "15m"}, "a wait, so a blip doesn't alert")
                self.assertIn(self.field(r, "severity"), {"warning", "critical"})
                for key in ("emoji", "summary", "description"):
                    self.assertTrue(self.field(r, key), key)
                self.assertIn("type: threshold", r)
                self.assertIn("expression: A", r)

    def test_rules_read_the_provisioned_data_source(self):
        ds = (MON / "grafana/provisioning/datasources/victoriametrics.yml").read_text()
        uid = re.search(r"^\s+uid:\s*(\S+)", ds, re.M).group(1)
        used = set(re.findall(r"datasourceUid: (\S+)", self.rules_text)) - {"__expr__"}
        self.assertEqual(used, {uid})

    def test_container_metrics_exist_in_the_exporter(self):
        used = set(re.findall(r"\bpi_\w+", "\n".join(self.field(r, "expr") or "" for r in self.rules)))
        # Metrics can come from docker-stats exporter or ci-runners exporter
        all_metrics = set(exporter.METRICS) | set(ci_exporter.METRICS)
        self.assertEqual(sorted(used - all_metrics), [])

    def test_alerts_with_buttons_stay_in_the_bot(self):
        # the bot's service down / back and PC down / back alerts have buttons Grafana can't send
        # and a container restarting over and over is autodiag's crash-loop message, with log and restart
        for metric in ("pi_container_up", "pi_container_health", "pi_container_restarts_total"):
            self.assertNotIn(metric, self.rules_text)

    def test_removed_rules_are_deleted_not_just_dropped(self):
        # Grafana keeps a provisioned rule that only vanished from the file; deleteRules removes it
        defined = {r.split("\n", 1)[0].strip() for r in self.rules}
        deleted = set(re.findall(r"^    uid: (\S+)$", self.rules_text.split("\ndeleteRules:", 1)[1], re.M))
        self.assertTrue({"pi-ci-exporter-down", "pi-offsite-exporter-down", "pi-container-restart-storm"} <= deleted)
        self.assertEqual(defined & deleted, set())

    def test_one_alert_per_stopped_collector(self):
        # pi-collector-down already covers every scrape job (`up` < 1, named by job): a rule for one
        # job's `up` would send a second message for the same exporter
        exprs = [self.field(r, "expr") or "" for r in self.rules]
        self.assertEqual([e for e in exprs if re.search(r"\bup\{", e)], [])
        self.assertEqual(sum(1 for e in exprs if e.strip("'") == "up"), 1)

    def test_telegram_settings_only_come_from_env(self):
        self.assertIn("bottoken: $GRAFANA_TELEGRAM_BOT_TOKEN\n", self.tg_text)
        self.assertIn("chatid: $GRAFANA_TELEGRAM_CHAT_ID\n", self.tg_text)
        self.assertIn('message: \'{{ template "pi.telegram" . }}\'', self.tg_text)
        self.assertIn('{{ define "pi.telegram" }}', self.tg_text)

    def test_compose_never_hands_grafana_an_empty_token(self):
        # Grafana 13.4 refuses to start with an empty bottoken ("could not find Bot Token in settings")
        g = svc("grafana")
        for name in ("GRAFANA_TELEGRAM_BOT_TOKEN", "GRAFANA_TELEGRAM_CHAT_ID"):
            m = re.search(rf"- {name}=\$\{{{name}:-([^}}]*)\}}", g)
            self.assertTrue(m, name)
            self.assertTrue(m.group(1), f"{name} needs a non-empty stand-in")
        self.assertIn("- ./monitoring/grafana/provisioning:/etc/grafana/provisioning:ro", g)

    def test_every_route_goes_to_a_contact_point_defined_here(self):
        defined = set(re.findall(r"^  - orgId: 1\n    name: (\S+)", self.tg_text, re.M))
        used = set(re.findall(r"receiver: (\S+)", self.tg_text))
        self.assertTrue(used)
        self.assertEqual(used - defined, set())

    def test_deploy_restarts_grafana_when_the_alerting_files_change(self):
        deploy = (ROOT / "scripts" / "pi-deploy.sh").read_text()
        self.assertIn("changed '^monitoring/grafana/provisioning/alerting/'", deploy)
        self.assertIn("docker restart grafana", deploy)

    def test_deploy_restarts_victoriametrics_when_the_scrape_list_changes(self):
        # the scrape list is a single mounted file: after a pull the running container still has the old one
        deploy = (ROOT / "scripts" / "pi-deploy.sh").read_text()
        self.assertIn("changed '^monitoring/victoriametrics/'", deploy)
        self.assertIn("docker restart victoriametrics", deploy)
        self.assertIn("./monitoring/victoriametrics/scrape.yml:/etc/victoriametrics/scrape.yml", svc("victoriametrics"))
