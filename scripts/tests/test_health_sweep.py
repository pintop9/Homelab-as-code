"""Tests for scripts/health_sweep.py: grouping, noise and ignore rules (no Docker needed)."""
import importlib.util
import os
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("health_sweep", os.path.join(HERE, "..", "health_sweep.py"))
hs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hs)


class Pattern(unittest.TestCase):
    def test_same_message_different_numbers_paths_ids_group_together(self):
        a = "[03:36:28.412] [ERR] [26] Error in Probe Provider for /media/shows/A/Season 1/a.mkv"
        b = "[04:10:02.001] [ERR] [9] Error in Probe Provider for /media/shows/B/Season 3/b.mkv"
        self.assertEqual(hs.pattern(a), hs.pattern(b))

    def test_different_messages_stay_apart(self):
        self.assertNotEqual(hs.pattern("[ERR] Error in Probe Provider for /x.mkv"),
                            hs.pattern("[ERR] Error in The Open Movie Database for /x.mkv"))

    def test_hex_ids_collapse(self):
        self.assertEqual(hs.pattern("container 0123456789abcdef died"), hs.pattern("container fedcba9876543210 died"))


class Noise(unittest.TestCase):
    def test_traceback_continuations_are_noise(self):
        for line in ("The above exception was the direct cause of the following exception:",
                     "--- End of inner exception stack trace ---"):
            self.assertTrue(hs.NOISE_RX.search(line), line)

    def test_info_lines_with_scary_words_are_noise(self):
        line = "2026-12-11T01:58:45 INFO [vpn] wireguard ... Typically i/o timeout errors indicate"
        self.assertTrue(hs.ERR_RX.search(line))
        self.assertTrue(hs.NOISE_RX.search(line))

    def test_real_errors_are_not_noise(self):
        for line in ("[ERR] Error in Probe Provider for /media/x.mkv",
                     "time=... level=error msg=\"Update execution failed\"",
                     "ERROR (utils:22) - BAZARR Error trying to get profiles from Radarr. Connection Error."):
            self.assertTrue(hs.ERR_RX.search(line), line)
            self.assertFalse(hs.NOISE_RX.search(line), line)


class Ignore(unittest.TestCase):
    def test_scoped_and_global_rules(self):
        with tempfile.NamedTemporaryFile("w", suffix=".ignore", delete=False) as fh:
            fh.write("# why: plex has no usb\nplex: libusb_init failed\n\n# why: everywhere\nharmless thing\n")
        old = hs.IGNORE_FILE
        try:
            hs.IGNORE_FILE = fh.name
            rules = hs.load_ignores()
        finally:
            hs.IGNORE_FILE = old
            os.unlink(fh.name)
        self.assertTrue(hs.ignored("plex", "Critical: libusb_init failed", rules))
        self.assertFalse(hs.ignored("jellyfin", "Critical: libusb_init failed", rules))   # scoped to plex
        self.assertTrue(hs.ignored("anything", "a harmless thing happened", rules))

    def test_repo_ignore_file_parses_and_every_rule_has_a_reason(self):
        path = os.path.join(HERE, "..", "health-sweep.ignore")
        lines = open(path, encoding="utf-8").read().splitlines()
        prev = ""
        for line in lines:
            if line.strip() and not line.startswith("#"):
                self.assertTrue(prev.startswith("#"), f"rule without a reason above it: {line}")
            if line.strip():
                prev = line if line.startswith("#") or not prev.startswith("#") else prev
        old = hs.IGNORE_FILE
        try:
            hs.IGNORE_FILE = path
            self.assertTrue(hs.load_ignores())
        finally:
            hs.IGNORE_FILE = old


class Missing(unittest.TestCase):
    CS = [{"Name": "/plex"}, {"Name": "/gluetun"}]

    def test_expected_service_without_any_container_is_a_problem(self):
        f = hs.check_missing(self.CS, {"plex": 1, "gluetun": 1, "qbittorrent": 1})
        self.assertEqual([(x["level"], x["where"]) for x in f], [("PROBLEM", "qbittorrent")])

    def test_service_switched_off_on_purpose_is_not_expected(self):
        self.assertEqual(hs.check_missing(self.CS, {"plex": 1, "qbittorrent": 0}), [])

    def test_nothing_known_about_compose_means_no_findings(self):
        self.assertEqual(hs.check_missing(self.CS, {}), [])


class StoppedContainerHealth(unittest.TestCase):
    """Docker keeps the last health result of a stopped container: that isn't a finding."""

    @staticmethod
    def _c(running, policy="no", name="/qbittorrent"):
        return {"Name": name, "RestartCount": 0, "HostConfig": {"RestartPolicy": {"Name": policy}},
                "State": {"Running": running, "ExitCode": 0, "FinishedAt": "2026-12-20T10:00:00Z",
                          "Health": {"Status": "unhealthy", "Log": [{"Output": "curl: (7) refused"}]}}}

    def test_stopped_on_purpose_with_stale_unhealthy_is_no_finding(self):
        self.assertEqual(hs.check_containers([self._c(False)]), [])

    def test_stopped_but_should_run_is_reported_once_not_for_its_health(self):
        got = hs.check_containers([self._c(False, "unless-stopped", "/jackett")])
        self.assertEqual([f["what"] for f in got], ["stopped but should be running"])

    def test_running_and_unhealthy_is_still_a_problem(self):
        got = hs.check_containers([self._c(True, "unless-stopped")])
        self.assertEqual([(f["level"], f["what"]) for f in got], [("PROBLEM", "healthcheck says unhealthy")])
        self.assertIn("refused", got[0]["detail"])


class Uplink(unittest.TestCase):
    NOW = 1_800_000_000.0

    def test_nothing_known_is_no_finding(self):
        self.assertEqual(hs.check_uplink(None, [], 24, self.NOW), [])
        self.assertEqual(hs.check_uplink({"state": "ok", "since": self.NOW - 60}, [], 24, self.NOW), [])

    def test_state_now(self):
        f = hs.check_uplink({"state": "internet", "since": self.NOW - 600}, [], 24, self.NOW)
        self.assertEqual((f[0]["level"], f[0]["where"]), ("PROBLEM", "uplink"))
        self.assertIn("no internet", f[0]["what"])
        self.assertIn("10 min", f[0]["what"])
        self.assertEqual(hs.check_uplink({"state": "degraded", "since": self.NOW}, [], 24, self.NOW)[0]["level"], "WARNING")

    def test_incidents_in_the_window_explain_the_timeouts(self):
        recent = {"start": self.NOW - 7200, "end": self.NOW - 3120, "worst": "internet", "max_loss": 0.39}
        old = {"start": self.NOW - 90_000 - 600, "end": self.NOW - 90_000, "worst": "dns"}
        running = {"start": self.NOW - 300, "end": None, "worst": "degraded"}
        f = hs.check_uplink(None, [old, recent, running, {"broken": True}], 24, self.NOW)
        self.assertEqual(len(f), 1)
        self.assertIn("(1 h 8 min)", f[0]["what"])
        self.assertIn("39% of packets re-sent", f[0]["what"])
        self.assertIn("the line's", f[0]["detail"])

    def test_reads_the_bots_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "uplink_state.json")
            with open(path, "w") as fh:
                fh.write('{"incidents": [{"start": 1, "end": 2, "worst": "dns"}], "open": {"start": 3, "end": null, "worst": "router"}}')
            old = hs.UPLINK_STATE_FILE
            hs.UPLINK_STATE_FILE = path
            try:
                self.assertEqual([i["worst"] for i in hs.uplink_incidents()], ["dns", "router"])
                with open(path, "w") as fh:
                    fh.write("not json")
                self.assertEqual(hs.uplink_incidents(), [])
                hs.UPLINK_STATE_FILE = os.path.join(tmp, "none.json")
                self.assertEqual(hs.uplink_incidents(), [])
            finally:
                hs.UPLINK_STATE_FILE = old


class DamagedLog(unittest.TestCase):
    """`docker logs` stops at the zero bytes a power cut leaves, and says nothing."""

    def docker(self, total, damaged_at=None, window_from=0):
        """A stand-in for `docker logs`: line n is written at minute n. Reading that meets the damage
        returns only what came before it."""
        def fake(cmd, timeout=60):
            self.reads += 1
            first = max(total - int(cmd[cmd.index("--tail") + 1]), 0)
            end = damaged_at if damaged_at is not None and first <= damaged_at else total
            return 0, "\n".join(f"2026-12-25T{n // 60:02d}:{n % 60:02d}:00.5Z line {n}"
                                for n in range(max(first, window_from), end))
        return fake

    def read(self, **kw):
        self.reads = 0
        with mock.patch.object(hs, "sh", self.docker(**kw)):
            return hs.read_log("app", 60)

    def test_a_whole_log_is_read_once_and_stripped_of_dockers_time(self):
        lines, hole = self.read(total=100)
        self.assertEqual((lines, hole), ([f"line {n}" for n in range(100)], None))
        self.assertEqual(self.reads, 2)

    def test_lines_after_the_damage_are_found(self):
        lines, hole = self.read(total=1000, damaged_at=400)
        self.assertEqual(lines[:400], [f"line {n}" for n in range(400)])
        self.assertEqual(lines[400:], [f"line {n}" for n in range(401, 1000)])      # everything but the damaged one
        self.assertEqual(hole, ("2026-12-25T06:39:00", "2026-12-25T06:41:00"))

    def test_damage_before_the_window_hides_nothing(self):
        lines, hole = self.read(total=1000, damaged_at=400, window_from=600)
        self.assertEqual(lines, [f"line {n}" for n in range(600, 1000)])

    def test_a_line_written_while_reading_is_not_damage(self):
        answers = [(0, "2026-12-25T01:00:00Z a"), (0, "2026-12-25T01:00:09Z b")] + [(0, "2026-12-25T01:00:00Z a\n2026-12-25T01:00:09Z b")] * 40
        with mock.patch.object(hs, "sh", lambda *_, **__: answers.pop(0)):
            lines, hole = hs.read_log("app", 60)
        self.assertEqual((lines, hole), (["a", "b"], None))

    def test_dockers_utc_times_are_shown_on_the_pis_clock(self):
        with mock.patch.dict(os.environ, {"TZ": "Europe/Berlin"}):
            time.tzset()
            self.assertEqual(hs.local("2026-12-25T06:39:00.123456789Z"), "2026-12-25 07:39:00")
            self.assertEqual(hs.local("2027-03-28T01:00:00Z"), "2027-03-28 03:00:00")       # summer time starts
            self.assertEqual(hs.local("2027-10-31T01:00:00Z"), "2027-10-31 02:00:00")       # and ends
            c = {"Name": "/app", "RestartCount": 4, "State": {"Running": True, "StartedAt": "2027-07-01T21:30:00Z"}}
            self.assertEqual(hs.check_containers([c])[0]["detail"], "running since 2027-07-01 23:30:00")
        time.tzset()
        self.assertEqual(hs.local(""), "?")

    def test_an_empty_log(self):
        self.assertEqual(self.read(total=0), ([], None))


class KeyServices(unittest.TestCase):
    NEW = ("pi-github-webhook", "seedbox-watch", "seedbox-sync.timer", "pi-ci-switch.timer", "pi-steps.socket")

    def sweep(self, **units):
        """check_services() with stand-in units: name -> (LoadState, UnitFileState, is-active)."""
        def fake(cmd, timeout=60):
            if cmd[:2] == ["systemctl", "show"]:
                load, enabled, _ = units.get(cmd[-1], ("not-found", "", "inactive"))
                return 0, (load if "LoadState" in cmd else enabled) + "\n"
            if cmd[:2] == ["systemctl", "is-active"]:
                return 3, units[cmd[-1]][2] + "\n"
            return 0, ""
        with mock.patch.object(hs, "sh", fake):
            return [(f["level"], f["where"]) for f in hs.check_services(24, [])]

    def test_a_stopped_deploy_seedbox_or_step_unit_is_a_problem(self):
        for unit in self.NEW:
            with self.subTest(unit=unit):
                self.assertEqual(self.sweep(**{unit: ("loaded", "enabled", "inactive")}), [("PROBLEM", unit)])

    def test_the_retired_timer_is_gone_and_units_not_installed_are_skipped(self):
        self.assertNotIn("pi-auto-update.timer", hs.KEY_SERVICES)
        self.assertEqual(self.sweep(), [])

    def test_a_unit_switched_off_on_purpose_is_no_finding(self):
        for state in ("disabled", "masked"):
            unit = ("masked" if state == "masked" else "loaded", state, "inactive")
            self.assertEqual(self.sweep(**{"seedbox-watch": unit}), [], state)
        # the firewall and the like are always reported
        self.assertEqual(self.sweep(ufw=("loaded", "disabled", "inactive")), [("PROBLEM", "ufw")])
        # and one that crashed is, however it was started
        self.assertEqual(self.sweep(**{"seedbox-watch": ("loaded", "disabled", "failed")}), [("PROBLEM", "seedbox-watch")])


class Secrets(unittest.TestCase):
    def test_a_key_in_a_logged_url_is_hidden(self):
        # Sonarr logs Jackett's key in the search URL; the report goes to Telegram
        line = "[Warn] HttpClient: HTTP Error - Res: [GET] http://gluetun:9117/api?t=tvsearch&apikey=abcdefghijklmnop1234&offset=0: 400"
        out = hs.hide_secrets(line)
        self.assertNotIn("abcdefghijklmnop1234", out)
        self.assertIn("apikey=(removed)&offset=0", out)
        self.assertEqual(hs.hide_secrets(out), out)                       # already hidden: left alone
        self.assertIn("password: (removed)", hs.hide_secrets("login failed, password: hunter2hunter2"))
        self.assertEqual(hs.hide_secrets("no token here, 12 tokens counted"), "no token here, 12 tokens counted")


if __name__ == "__main__":
    unittest.main()
