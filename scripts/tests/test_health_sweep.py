"""Tests for scripts/health_sweep.py: grouping, noise and ignore rules (no Docker needed)."""
import importlib.util
import os
import tempfile
import unittest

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


if __name__ == "__main__":
    unittest.main()
