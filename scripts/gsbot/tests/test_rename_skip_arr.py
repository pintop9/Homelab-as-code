"""Auto-rename leaves Sonarr's and Radarr's grabs alone (renamer.py).

They import from where qBittorrent saved the torrent; once the bot moved the files into
"Show/Season 01/…", Sonarr failed with "Unable to Import. Path matches client base
download directory".
"""
import asyncio
import unittest
from types import SimpleNamespace
from unittest import mock

import renamer


def T(h, name, category="", save_path="/downloads"):
    return {"hash": h * 40, "name": name, "category": category, "save_path": save_path,
            "progress": 1, "state": "uploading", "size": 1}


class SkipArr(unittest.TestCase):
    def run_round(self, items):
        s = dict(renamer.DEFAULTS, baseline=1, done=[], junk=False, notify=False)
        planned = []

        def make_plan(t, _s):
            planned.append(t["category"])
            return {"pairs": []}

        with mock.patch.object(renamer, "load_settings", return_value=s), \
                mock.patch.object(renamer, "save_settings"), \
                mock.patch.object(renamer.torrent, "qbit_is_configured", return_value=True), \
                mock.patch.object(renamer.torrent, "qbit_downloads", return_value=items), \
                mock.patch.object(renamer, "make_plan", side_effect=make_plan):
            asyncio.run(renamer.auto_job(SimpleNamespace(bot=None)))
        return planned, s

    def test_sonarr_and_radarr_grabs_are_skipped(self):
        items = [T("a", "Show.S01E01.1080p", "tv-sonarr"), T("b", "Show.S01E02.1080p", "Radarr"),
                 T("c", "Show.S01E03.1080p", "")]
        planned, s = self.run_round(items)
        self.assertEqual(planned, [""])                       # only the bot's own download
        self.assertEqual(set(s["done"]), {"a" * 40, "b" * 40, "c" * 40})  # not checked again

    def test_categories_from_env(self):
        with mock.patch.object(renamer, "SKIP_CATEGORIES", {"anime"}):
            self.assertTrue(renamer.arr_owned({"category": "Anime"}))
            self.assertFalse(renamer.arr_owned({"category": "tv-sonarr"}))
        self.assertTrue(renamer.arr_owned({"category": " tv-sonarr "}))
        self.assertFalse(renamer.arr_owned({}))


if __name__ == "__main__":
    unittest.main()
