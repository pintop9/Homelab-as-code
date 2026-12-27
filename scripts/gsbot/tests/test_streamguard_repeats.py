import asyncio
import unittest
from unittest import mock

import streamguard as sg


class BoostRestoreTests(unittest.TestCase):
    """A docker error that isn't "no such container" must not drop the saved weights."""

    def setUp(self):
        sg._state["boost_saved"] = {"qbittorrent": {"shares": 1024, "res": 0}}
        self.updates = []

    def test_docker_hiccup_keeps_saved_values(self):
        with mock.patch.object(sg, "_docker", lambda *a: (1, "ssh: connect to host media: timed out")):
            self.assertEqual(sg._boost_off(), [])
        self.assertEqual(sg._state["boost_saved"], {"qbittorrent": {"shares": 1024, "res": 0}})

    def test_restored_on_the_next_round(self):
        def ok(*a):
            if a[0] == "inspect":
                return 0, "true 128 6291456 0"
            self.updates.append(a)
            return 0, ""
        with mock.patch.object(sg, "_docker", lambda *a: (1, "Cannot connect to the Docker daemon")):
            sg._boost_off()
        with mock.patch.object(sg, "_docker", ok):
            self.assertEqual(sg._boost_off(), ["qbittorrent"])
        self.assertEqual(self.updates, [("update", "--cpu-shares", "1024", "--memory-reservation",
                                         str(6 * 2**20), "qbittorrent")])
        self.assertEqual(sg._state["boost_saved"], {})

    def test_removed_container_is_dropped(self):
        with mock.patch.object(sg, "_docker", lambda *a: (1, "Error: No such object: qbittorrent")):
            self.assertEqual(sg._boost_off(), [])
        self.assertEqual(sg._state["boost_saved"], {})

    def test_boost_on_skips_unknown_container(self):
        sg._state["boost_saved"] = {}
        with mock.patch.object(sg, "BACKGROUND", ["sonarr"]), \
             mock.patch.object(sg, "_docker", lambda *a: (1, "ssh: timed out")):
            self.assertEqual(sg._boost_on({"Plex"}), [])
        self.assertEqual(sg._state["boost_saved"], {})


def _stream(sid, remote=True, mode="direct"):
    return {"server": "Plex", "id": sid, "user": "u", "title": "Dune", "remote": remote,
            "mode": mode, "paused": False}


class WatchAlertTests(unittest.TestCase):
    def setUp(self):
        sg._state["seen"] = None
        sg._state["warned"] = {}
        sg._state["qbit_up_mbps"] = 0
        self.sent = []

    async def _fake_alert(self, context, text):
        await asyncio.sleep(0)          # yield, like a real Telegram send
        self.sent.append(text)

    def run_alerts(self, *calls):
        async def go():
            await asyncio.gather(*(sg._watch_alerts(None, *c) for c in calls))
        with mock.patch.object(sg, "_alert", self._fake_alert), mock.patch.object(sg, "ALERTS", "remote"), \
             mock.patch.object(sg, "_hermes", None):
            asyncio.run(go())

    def test_failed_read_does_not_reannounce(self):
        self.run_alerts(([_stream("plex:1")], ""))       # learn after restart
        self.run_alerts(([], "Plex: URLError: timed out"))
        self.run_alerts(([_stream("plex:1")], ""))
        self.assertEqual(self.sent, [])

    def test_overlapping_ticks_announce_once(self):
        sg._state["seen"] = set()
        self.run_alerts(([_stream("plex:2")], ""), ([_stream("plex:2")], ""))
        self.assertEqual(len(self.sent), 1)

    def test_new_stream_still_announced(self):
        sg._state["seen"] = set()
        self.run_alerts(([_stream("plex:3")], ""))
        self.assertEqual(len(self.sent), 1)

    def test_convert_warnings_pruned_when_stream_ends(self):
        sg._state["seen"] = set()
        self.run_alerts(([_stream("plex:4", mode="convert")], ""))
        self.assertIn("convert:plex:4", sg._state["warned"])
        self.run_alerts(([], "Plex: URLError: timed out"))   # failed read: keep it
        self.assertIn("convert:plex:4", sg._state["warned"])
        self.run_alerts(([], ""))
        self.assertNotIn("convert:plex:4", sg._state["warned"])


if __name__ == "__main__":
    unittest.main()
