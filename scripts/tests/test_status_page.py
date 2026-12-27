"""Tests for monitoring/status/server.py, the public status page: what it shows, what it must never show,
and that it answers three addresses with GET and nothing else. VictoriaMetrics is a stand-in."""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import io
import json
import os
import re
import sys
import threading
import time
import unittest
import unittest.mock
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ci_ports import local_server  # noqa: E402  the Pi's runner may only reach some ports

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("status_server", ROOT / "monitoring" / "status" / "server.py")
sp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sp)

NOW = 1_800_000_000


def raw(**over) -> dict:
    """Answers as VictoriaMetrics gives them, for a healthy Pi."""
    r = {
        "age": [({}, 20.0)], "uptime": [({}, 500000.0)], "cpu": [({}, 37.2)], "cores": [({}, 4.0)],
        "load": [({}, 1.7)], "memory": [({}, 62.0)], "temp": [({}, 53.0)],
        "net_down": [({}, 361600.0)], "net_up": [({}, 1.3e6)],
        "disk_size": [({"mountpoint": "/"}, 125e9), ({"mountpoint": "/mnt/Giant"}, 24e12),
                      ({"mountpoint": "/storage/shows"}, 28e12), ({"mountpoint": "/var/lib/docker/x"}, 1e9)],
        "disk_free": [({"mountpoint": "/"}, 59e9), ({"mountpoint": "/mnt/Giant"}, 21e12),
                      ({"mountpoint": "/storage/shows"}, 23e12), ({"mountpoint": "/var/lib/docker/x"}, 1e8)],
        "uplink": [({"state": "ok"}, 1.0)], "uplink_ok": [({}, 1.0)],
        "app_up": [({"name": "jellyfin"}, 1.0), ({"name": "pihole"}, 1.0), ({"name": "qbittorrent"}, 1.0),
                   ({"name": "jackett"}, 1.0), ({"name": "kometa"}, 0.0)],
        "app_health": [({"name": "jellyfin", "state": "healthy"}, 1.0), ({"name": "pihole", "state": "healthy"}, 1.0),
                       ({"name": "qbittorrent", "state": "healthy"}, 1.0), ({"name": "jackett", "state": "healthy"}, 1.0)],
        "runner_total": [({"labels": "pi"}, 1.0), ({"labels": "pc-ci"}, 6.0)],
        "runner_online": [({"labels": "pi"}, 1.0), ({"labels": "pc-ci"}, 3.0)],
        "runner_busy": [({"labels": "pi"}, 0.0), ({"labels": "pc-ci"}, 1.0)],
        "jobs_waiting": [({}, 2.0)], "job_wait": [({}, 95.0)], "deploy": [({}, NOW - 3600.0)],
    }
    r.update(over)
    return r


class Figures(unittest.TestCase):
    def test_a_healthy_pi(self):
        d = sp.build(raw(), NOW)
        self.assertEqual((d["state"], d["summary"], d["fresh"]), ("good", "All systems normal", True))
        self.assertEqual(d["pi"]["cores"], 4)
        self.assertEqual([k["name"] for k in d["disks"]], ["Pool: shows", "System", "Giant"])   # pools first; no other mounts
        self.assertEqual(round(d["disks"][1]["used_percent"]), 53)
        self.assertEqual(d["runners"], [{"group": "pc-ci", "total": 6, "online": 3, "busy": 1},
                                        {"group": "pi", "total": 1, "online": 1, "busy": 0}])
        self.assertEqual(d["ci"], {"jobs_waiting": 2, "oldest_wait_seconds": 95.0})

    def test_no_fresh_data_is_said_not_shown_as_fine(self):
        for r in ({}, raw(age=[({}, 900.0)])):
            d = sp.build(r, NOW)
            self.assertEqual((d["state"], d["fresh"]), ("unknown", False))
            self.assertIn("No fresh data", d["summary"])
            self.assertNotIn("pi", d)
            self.assertIn("No fresh data", sp.page(d))

    def test_hidden_apps_are_counted_not_named(self):
        d = sp.build(raw(), NOW)
        self.assertEqual([a["name"] for a in d["apps"]], ["jellyfin", "pihole"])
        self.assertEqual(d["other_apps"], {"total": 2, "running": 2})
        text = sp.page(d) + json.dumps(d)
        for name in ("qbittorrent", "jackett", "kometa"):
            self.assertNotIn(name, text)

    def test_a_stopped_app_is_not_a_fault_an_unhealthy_one_is(self):
        stopped = sp.build(raw(app_up=[({"name": "jellyfin"}, 0.0), ({"name": "qbittorrent"}, 0.0)], app_health=[]), NOW)
        self.assertEqual(stopped["apps"], [{"name": "jellyfin", "state": "stopped"}])
        self.assertEqual(stopped["other_apps"]["total"], 0)
        self.assertEqual(stopped["state"], "good")
        sick = sp.build(raw(app_health=[({"name": "jellyfin", "state": "unhealthy"}, 1.0)]), NOW)
        self.assertEqual(sick["state"], "warning")
        self.assertIn("1 app not running well", sick["summary"])
        hidden = sp.build(raw(app_health=[({"name": "jackett", "state": "unhealthy"}, 1.0)]), NOW)
        self.assertEqual(hidden["other_apps"], {"total": 2, "running": 1})
        self.assertEqual(hidden["state"], "warning")

    def test_trouble_is_named(self):
        self.assertEqual(sp.build(raw(uplink=[({"state": "internet"}, 1.0)]), NOW)["state"], "critical")
        self.assertEqual(sp.build(raw(uplink=[({"state": "degraded"}, 1.0)]), NOW)["state"], "warning")
        hot = sp.build(raw(temp=[({}, 84.0)]), NOW)
        self.assertEqual((hot["state"], hot["pi"]["temperature_state"]), ("critical", "critical"))
        self.assertEqual(hot["summary"], "The Pi is running hot")
        full = sp.build(raw(disk_free=[({"mountpoint": "/"}, 5e9), ({"mountpoint": "/mnt/Giant"}, 21e12),
                                       ({"mountpoint": "/storage/shows"}, 23e12)]), NOW)
        self.assertEqual(full["state"], "warning")
        self.assertIn("1 disk nearly full", full["summary"])
        two = sp.build(raw(temp=[({}, 78.0)], memory=[({}, 95.0)]), NOW)
        self.assertIn("and 1 more", two["summary"])

    def test_disk_names_carry_no_paths(self):
        self.assertEqual(sp.disk_name("/"), "System")
        self.assertEqual(sp.disk_name("/mnt/Samsung_SSD"), "Samsung SSD")
        self.assertEqual(sp.disk_name("/storage/movies"), "Pool: movies")
        for mount in ("/boot/firmware", "/mnt/HDD/appdata", "/var/lib/docker", "/home/pi"):
            self.assertIsNone(sp.disk_name(mount))

    def test_the_clock_is_local_in_summer_and_winter(self):
        # around both clock changes: Sunday 28 March 2027 at 02:00 (to 03:00), Sunday 31 October 2027 at 03:00 (to 02:00)
        for utc, shown in (("2026-12-27T04:20", "27 Dec 2026, 05:20"), ("2027-07-01T21:30", "01 Jul 2027, 23:30"),
                           ("2027-03-28T00:59", "28 Mar 2027, 01:59"), ("2027-03-28T01:00", "28 Mar 2027, 03:00"),
                           ("2027-10-31T00:59", "31 Oct 2027, 02:59"), ("2027-10-31T01:00", "31 Oct 2027, 02:00")):
            ts = datetime.fromisoformat(utc + "+00:00").timestamp()
            self.assertEqual(sp.clock(ts), shown + ":00 Germany time")
            with unittest.mock.patch.dict(os.environ, {"TZ": "America/New_York"}):      # the container's own zone doesn't matter
                time.tzset()
                self.assertIn(f"Updated {shown}:00 Germany time.", sp.page(sp.build(raw(), ts)))
            time.tzset()

    def test_words_for_sizes_and_times(self):
        self.assertEqual(sp.size(23.1e12), "23.1 TB")
        self.assertEqual(sp.size(491e9), "491 GB")
        self.assertEqual(sp.speed(361600), "361.6 kbit/s")
        self.assertEqual(sp.speed(None), "–")
        self.assertEqual(sp.span(500000), "5 days")
        self.assertEqual(sp.span(5400), "1 h 30 min")


class NothingSensitive(unittest.TestCase):
    def test_queries_never_bring_back_machine_or_runner_names(self):
        """Each query is one number, or grouped by a label that is safe to show. `instance` (an address),
        `runner` (machine and user names) and `device` never come back."""
        allowed = {"mountpoint", "state", "name", "labels"}
        for key, q in sp.QUERIES.items():
            by = set()
            for group in re.findall(r"by \(([^)]*)\)", q):
                by |= {x.strip() for x in group.split(",")}
            by.discard("cpu")                      # inside count(count by (cpu) ...): only the count comes out
            self.assertLessEqual(by, allowed, key)
            agg = re.match(r"\s*(?:\d+ \* )?\(?\s*(?:max|sum|count|avg|time\(\) - max|8 \* sum|100 \* \(1 - (?:avg|max))", q)
            self.assertTrue(agg, f"{key} isn't aggregated: {q}")

    def test_the_page_escapes_what_it_shows(self):
        d = sp.build(raw(app_up=[({"name": "<script>alert(1)</script>"}, 1.0)], app_health=[],
                         runner_total=[({"labels": '"><img src=x>'}, 1.0)]), NOW)
        text = sp.page(d)
        self.assertNotIn("<script>", text)
        self.assertNotIn("<img", text)
        self.assertIn("&lt;script&gt;", text)

    def test_the_only_script_is_the_pages_own_and_carries_no_data(self):
        policy = sp.HEADERS["Content-Security-Policy"]
        for d in (sp.build(raw(), NOW), sp.build({}, NOW)):
            scripts = re.findall(r"<script([^>]*)>(.*?)</script>", sp.page(d), re.S)
            self.assertEqual([code for _, code in scripts], [sp.SCRIPT])    # the same text whatever the figures are
            self.assertNotIn("src", scripts[0][0])
            digest = base64.b64encode(hashlib.sha256(scripts[0][1].encode()).digest()).decode()
            self.assertIn(f"script-src 'sha256-{digest}';", policy)         # or the browser refuses to run it
        self.assertIn("connect-src 'self';", policy)
        self.assertNotIn("unsafe-inline", policy.split("script-src", 1)[1])
        self.assertNotIn("innerHTML", sp.SCRIPT)
        self.assertEqual(re.findall(r"fetch\(([^,]+),", sp.SCRIPT), ['"/"'])  # no address but the page itself

    def test_the_menu_links_to_every_section_and_marks_trouble(self):
        sick = raw(temp=[({}, 84.0)], app_health=[({"name": "jackett", "state": "unhealthy"}, 1.0)])
        for r, marked in ((raw(), []), (sick, ["#s-pi", "#s-apps"]), (raw(uplink=[({"state": "dns"}, 1.0)]), ["#s-internet"]),
                          (raw(disk_size=[], runner_total=[], app_up=[]), [])):
            text = sp.page(sp.build(r, NOW))
            nav = re.search(r'<nav id="nav"[^>]*>(.*?)</nav>', text).group(1)
            links = re.findall(r'<a href="#(s-\w+)">', nav)
            self.assertEqual(links, re.findall(r'<h2 id="([^"]+)">', text))       # every section, in the page's order
            self.assertEqual(text.count("<h2"), len(links))
            self.assertEqual(["#" + a.split('"', 1)[0] for a in nav.split('href="#')[1:] if "has a problem" in a], marked)
            self.assertLess(text.index('<nav id="nav"'), text.index('id="figures"'))   # outside what a refresh replaces
        self.assertRegex(sp.page(sp.build({}, NOW)), r'<nav id="nav"[^>]* hidden></nav>')

    def test_the_script_waits_longer_than_the_server_can_take(self):
        self.assertGreater(int(re.search(r"WAIT = (\d+)", sp.SCRIPT).group(1)), 2 * 1000 * sp.ASK_SECONDS)

    def test_the_page_can_be_refreshed_with_and_without_scripts(self):
        for d in (sp.build(raw(), NOW), sp.build({}, NOW)):
            text = sp.page(d)
            self.assertRegex(text, r'<button id="refresh" type="button" hidden>.*Refresh</span></button>')
            self.assertIn('<noscript><meta http-equiv="refresh" content="60"></noscript>', text)
            for part in ("head", "msg", "figures"):                         # what the script swaps
                self.assertEqual(text.count(f'id="{part}"'), 1, part)
        self.assertTrue(re.search(r'id="figures"[^>]*></div>', text))        # no figures: how the script knows

    def test_the_page_asks_not_to_be_indexed_and_fetches_nothing_from_elsewhere(self):
        text = sp.page(sp.build(raw(), NOW))
        self.assertNotIn("http://", text)
        self.assertNotIn("https://", text)                     # nothing is fetched from anywhere else
        self.assertIn('name="robots" content="noindex,nofollow"', text)
        self.assertNotRegex(text, r"\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b")   # no addresses
        self.assertNotIn("/mnt/", text)
        self.assertNotIn("/storage/", text)

    def test_status_colours_come_with_a_mark_and_a_word(self):
        text = sp.page(sp.build(raw(app_health=[({"name": "jellyfin", "state": "unhealthy"}, 1.0)]), NOW))
        self.assertIn('class="dot critical" aria-hidden="true">✕</span>', text)
        self.assertIn('<div class="s">unhealthy</div>', text)


class Served(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.asked = []

        def fake(query, timeout=8):
            cls.asked.append(query)
            key = next(k for k, q in sp.QUERIES.items() if q == query)
            return raw()[key]
        cls.real_ask, sp.ask = sp.ask, fake
        sp.CACHE = sp.Cache()
        cls.httpd = local_server(ThreadingHTTPServer, sp.Handler)
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        sp.ask = cls.real_ask

    def get(self, path, method="GET"):
        req = urllib.request.Request(self.base + path, method=method, data=b"x" if method in ("POST", "PUT") else None)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, dict(r.headers), r.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()

    def test_three_addresses_and_nothing_else(self):
        code, headers, body = self.get("/")
        self.assertEqual(code, 200)
        self.assertIn(b"All systems normal", body)
        self.assertIn("text/html", headers["Content-Type"])
        code, headers, body = self.get("/status.json")
        self.assertEqual((code, json.loads(body)["state"]), (200, "good"))
        self.assertEqual(self.get("/health")[2], b"ok\n")
        for path in ("/metrics", "/api/v1/query?query=up", "/status", "/../etc/passwd", "/github", "/favicon.ico"):
            self.assertEqual(self.get(path)[0], 404, path)

    def test_read_only(self):
        for method in ("POST", "PUT", "DELETE", "PATCH", "OPTIONS"):
            self.assertEqual(self.get("/", method)[0], 405, method)

    def test_what_a_visitor_sends_changes_nothing(self):
        plain = self.get("/status.json")[2]
        before = len(self.asked)
        self.assertEqual(self.get("/status.json?query=node_uname_info&name=x")[2], plain)
        self.assertEqual(len(self.asked), before)               # answered from what is kept: no new query at all
        self.assertLessEqual(set(self.asked), set(sp.QUERIES.values()))

    def test_a_refresh_gets_the_newest_figures_but_many_cost_one_round_of_queries(self):
        sp.CACHE = sp.Cache()
        self.asked.clear()
        with ThreadPoolExecutor(8) as pool:                                  # everyone presses Refresh at once
            answers = list(pool.map(lambda _: self.get("/"), range(40)))
        self.assertEqual({code for code, _, _ in answers}, {200})
        self.assertEqual(len(self.asked), len(sp.QUERIES))
        self.assertEqual({h["Cache-Control"] for _, h, _ in answers}, {"no-store"})   # nothing on the way keeps a copy
        self.assertEqual(self.get("/status.json")[1]["Cache-Control"], "no-store")
        sp.CACHE.at -= sp.CACHE_SECONDS                                      # a moment later: asked again
        self.get("/")
        self.assertEqual(len(self.asked), 2 * len(sp.QUERIES))
        self.assertLessEqual(5, sp.CACHE_SECONDS)
        self.assertLessEqual(sp.CACHE_SECONDS, 10)

    def test_headers_lock_the_page_down(self):
        _, headers, _ = self.get("/")
        self.assertIn("default-src 'none'", headers["Content-Security-Policy"])
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(headers["Referrer-Policy"], "no-referrer")
        self.assertIn("noindex", headers["X-Robots-Tag"])
        self.assertNotIn("Python", headers.get("Server", ""))

    def test_a_visitor_who_hangs_up_leaves_no_traceback(self):
        h = sp.Handler.__new__(sp.Handler)
        h.path, h.command, h.request_version, h.requestline = "/", "GET", "HTTP/1.1", "GET / HTTP/1.1"
        for gone in (BrokenPipeError, ConnectionResetError):
            h.close_connection = False
            h.wfile = unittest.mock.Mock(write=unittest.mock.Mock(side_effect=gone))
            h.do_GET()
            self.assertTrue(h.close_connection)

    def test_victoriametrics_down_is_no_data_not_an_error(self):
        def broken(query, timeout=8):
            raise OSError("connection refused")
        old, sp.ask = sp.ask, broken
        try:
            d = sp.Cache().get()
        finally:
            sp.ask = old
        self.assertEqual((d["state"], d["fresh"]), ("unknown", False))

    def test_the_queries_share_one_time_limit(self):
        limits = []

        def slow(query, timeout):
            limits.append(timeout)
            time.sleep(0.02)
            return []
        with unittest.mock.patch.object(sp, "ask", slow):
            sp.Cache().get()
        self.assertEqual(limits, sorted(limits, reverse=True))
        self.assertLessEqual(limits[0], sp.ASK_SECONDS)
        self.assertLess(limits[-1], sp.ASK_SECONDS - 0.02 * (len(limits) - 2))

    def test_victoriametrics_is_asked_for_its_newest_values(self):
        with unittest.mock.patch.object(sp.urllib.request, "urlopen") as opened:
            opened.return_value.__enter__.return_value = io.BytesIO(b'{"data":{"result":[]}}')
            self.assertEqual(self.__class__.real_ask("up"), [])
        self.assertTrue(opened.call_args.args[0].endswith("/api/v1/query?query=up&nocache=1"))


class Stack(unittest.TestCase):
    def test_the_service_listens_on_localhost_only(self):
        compose = (ROOT / "docker-compose.yml").read_text()
        svc = compose.split("\n  status-page:\n", 1)[1].split("\n  # ", 1)[0]
        self.assertIn("LISTEN=127.0.0.1:9105", svc)
        self.assertIn("read_only: true", svc)
        self.assertIn("./monitoring/status/server.py:/app/server.py:ro", svc)
        self.assertNotIn("ports:", svc)
        self.assertNotIn("docker.sock", svc)
        self.assertNotIn("env_file", svc)                     # no secrets file is given to a public page


if __name__ == "__main__":
    unittest.main()
