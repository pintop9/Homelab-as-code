"""QBIT_SEEDBOX=on: new downloads go to the seedbox's qBittorrent with an sb-* category."""
import os
import tempfile
import unittest
from unittest import mock

import torrent2 as t


class FakeQbit:
    def __init__(self, name):
        self.name, self.added = name, []

    def info(self, hashes):
        return [{"hash": h, "name": "x", "state": "downloading", "category": c}
                for (h, c) in self.added if h in hashes]

    def downloads(self, category=None):
        return []

    def add(self, urls, *, category="", save_path="", paused=False, torrent_file=None, tags=()):
        self.added.append(("a" * 40, category))
        self.last = {"urls": urls, "category": category, "save_path": save_path}
        return {"state": "added"}


class SeedboxAdds(unittest.TestCase):
    def setUp(self):
        self.env = os.path.join(tempfile.mkdtemp(), "seedbox.env")
        with open(self.env, "w") as fh:
            fh.write("SEEDBOX_QBIT_URL=https://u.s.seedbox.example.com/qbittorrent   # comment\n"
                     "SEEDBOX_QBIT_USER=\"me\"\nSEEDBOX_QBIT_PASS=pw\n")

    def test_off_by_default(self):   # with a qBittorrent on the Pi (without one: test_seedbox_only.py)
        with mock.patch.object(t, "QBIT_SEEDBOX", False), mock.patch.object(t, "SEEDBOX_ENV", self.env), \
                mock.patch.object(t, "QBIT_USER", "admin"), mock.patch.object(t, "QBIT_PASS", "pw"):
            self.assertFalse(t.seedbox_adds_on())

    def test_needs_the_login(self):
        with open(self.env, "w") as fh:
            fh.write("SEEDBOX_QBIT_URL=https://u.s.seedbox.example.com/qbittorrent\nSEEDBOX_QBIT_PASS=   # e.g. x\n")
        with mock.patch.object(t, "QBIT_SEEDBOX", True), mock.patch.object(t, "SEEDBOX_ENV", self.env):
            self.assertFalse(t.seedbox_adds_on())

    def test_reads_login_like_the_sync(self):
        with mock.patch.object(t, "SEEDBOX_ENV", self.env):
            self.assertEqual(t._seedbox_settings(), {"SEEDBOX_QBIT_URL": "https://u.s.seedbox.example.com/qbittorrent",
                                                     "SEEDBOX_QBIT_USER": "me", "SEEDBOX_QBIT_PASS": "pw"})

    def test_categories_follow_the_media_folder(self):
        self.assertEqual(t._seedbox_category(t.QBIT_MOVIES_PATH), "sb-movies")
        self.assertEqual(t._seedbox_category(t.QBIT_SHOWS_PATH), "sb-shows")
        self.assertEqual(t._seedbox_category(t.QBIT_AUDIOBOOKS_PATH), "sb-audiobooks")
        self.assertEqual(t._seedbox_category(None), "sb-other")

    def test_magnet_goes_to_the_seedbox_not_the_pi(self):
        pi, seedbox = FakeQbit("pi"), FakeQbit("seedbox")
        magnet = "magnet:?xt=urn:btih:" + "a" * 40 + "&tr=https%3A%2F%2Ftracker.example%2Fannounce"
        with mock.patch.object(t, "QBIT_SEEDBOX", True), mock.patch.object(t, "SEEDBOX_ENV", self.env), \
                mock.patch.object(t, "_get_qbit", return_value=pi), \
                mock.patch.object(t, "_get_seedbox_qbit", return_value=seedbox):
            res = t.qbit_add_verified({"magnet": magnet, "title": "x", "private": True},
                                      save_path=t.QBIT_SHOWS_PATH, verify_seconds=1)
        self.assertTrue(res["ok"], res)
        self.assertEqual(pi.added, [])
        self.assertEqual(seedbox.last["category"], "sb-shows")
        self.assertEqual(seedbox.last["save_path"], "")
        self.assertEqual(seedbox.last["urls"], [magnet])    # private: sent unchanged


if __name__ == "__main__":
    unittest.main()
