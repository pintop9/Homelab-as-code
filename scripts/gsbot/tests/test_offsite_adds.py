"""QBIT_OFFSITE=on: new downloads go to the offsite box's qBittorrent with an sb-* category."""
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


class OffsiteAdds(unittest.TestCase):
    def setUp(self):
        self.env = os.path.join(tempfile.mkdtemp(), "offsite.env")
        with open(self.env, "w") as fh:
            fh.write("OFFSITE_QBIT_URL=https://u.s.offsite.example.com/qbittorrent   # comment\n"
                     "OFFSITE_QBIT_USER=\"me\"\nOFFSITE_QBIT_PASS=pw\n")

    def test_off_by_default(self):   # with a qBittorrent on the Pi (without one: test_offsite_only.py)
        with mock.patch.object(t, "QBIT_OFFSITE", False), mock.patch.object(t, "OFFSITE_ENV", self.env), \
                mock.patch.object(t, "QBIT_USER", "admin"), mock.patch.object(t, "QBIT_PASS", "pw"):
            self.assertFalse(t.offsite_adds_on())

    def test_needs_the_login(self):
        with open(self.env, "w") as fh:
            fh.write("OFFSITE_QBIT_URL=https://u.s.offsite.example.com/qbittorrent\nOFFSITE_QBIT_PASS=   # e.g. x\n")
        with mock.patch.object(t, "QBIT_OFFSITE", True), mock.patch.object(t, "OFFSITE_ENV", self.env):
            self.assertFalse(t.offsite_adds_on())

    def test_reads_login_like_the_sync(self):
        with mock.patch.object(t, "OFFSITE_ENV", self.env):
            self.assertEqual(t._offsite_settings(), {"OFFSITE_QBIT_URL": "https://u.s.offsite.example.com/qbittorrent",
                                                     "OFFSITE_QBIT_USER": "me", "OFFSITE_QBIT_PASS": "pw"})

    def test_categories_follow_the_media_folder(self):
        self.assertEqual(t._offsite_category(t.QBIT_MOVIES_PATH), "sb-movies")
        self.assertEqual(t._offsite_category(t.QBIT_SHOWS_PATH), "sb-shows")
        self.assertEqual(t._offsite_category(t.QBIT_AUDIOBOOKS_PATH), "sb-audiobooks")
        self.assertEqual(t._offsite_category(None), "sb-other")

    def test_magnet_goes_to_the_offsite_not_the_pi(self):
        pi, offsite = FakeQbit("pi"), FakeQbit("offsite")
        magnet = "magnet:?xt=urn:btih:" + "a" * 40 + "&tr=https%3A%2F%2Ftracker.example%2Fannounce"
        with mock.patch.object(t, "QBIT_OFFSITE", True), mock.patch.object(t, "OFFSITE_ENV", self.env), \
                mock.patch.object(t, "_get_qbit", return_value=pi), \
                mock.patch.object(t, "_get_offsite_qbit", return_value=offsite):
            res = t.qbit_add_verified({"magnet": magnet, "title": "x", "private": True},
                                      save_path=t.QBIT_SHOWS_PATH, verify_seconds=1)
        self.assertTrue(res["ok"], res)
        self.assertEqual(pi.added, [])
        self.assertEqual(offsite.last["category"], "sb-shows")
        self.assertEqual(offsite.last["save_path"], "")
        self.assertEqual(offsite.last["urls"], [magnet])    # private: sent unchanged


if __name__ == "__main__":
    unittest.main()
