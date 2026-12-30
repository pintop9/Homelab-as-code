"""Tests for scripts/move-hidden-folders.py: the plan, and what it asks qBittorrent to change."""
import importlib.util
import os
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("move_hidden", os.path.join(HERE, "..", "move-hidden-folders.py"))
mh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mh)


class Plan(unittest.TestCase):
    def setUp(self):
        self.st = tempfile.mkdtemp()
        for d in ("shows/.tv-sonarr", "shows/.offsite-incoming", "shows/.hermes-trash-20261211-Old",
                  "shows/.offsite-tv-sonarr", "movies/.offsite-radarr",
                  "shows/Fauda", "movies/.radarr", "movies/.offsite-incoming", "movies/.incoming",
                  "shows/.incoming"):
            os.makedirs(os.path.join(self.st, d))
        open(os.path.join(self.st, "shows", ".plexignore"), "w").close()   # a file: never moved
        self.libs = [os.path.join(self.st, "shows"), os.path.join(self.st, "movies")]

    def test_every_hidden_folder_goes_up_one_level(self):
        got = {os.path.relpath(s, self.st): os.path.relpath(d, self.st) for s, d in mh.plan(self.libs, self.st)}
        self.assertEqual(got, {
            "shows/.tv-sonarr": "tv-sonarr",
            "shows/.incoming": "incoming",
            "movies/.radarr": "radarr",
            "movies/.incoming": "incoming-movies",                 # same name in both: kept apart
        })   # .offsite-* stay: the offsite box sync stages there, and Sonarr/Radarr import from there

    def test_leftovers_move_and_clashes_stay(self):
        src, dst = os.path.join(self.st, "movies", ".radarr"), os.path.join(self.st, "radarr")
        os.makedirs(os.path.join(src, "Old.Movie"))
        os.makedirs(os.path.join(src, "Clash"))
        os.makedirs(os.path.join(dst, "Clash"))
        self.assertEqual(mh.move_leftovers(src, dst), ["Clash"])
        self.assertTrue(os.path.isdir(os.path.join(dst, "Old.Movie")))
        self.assertTrue(os.path.isdir(os.path.join(src, "Clash")))


class FakeQbit:
    def __init__(self):
        self.sent = []

    def call(self, path, form=None):
        if path == "/api/v2/torrents/categories":
            return {"tv-sonarr": {"savePath": "/shows_downloads/.tv-sonarr"},
                    "radarr": {"savePath": "/storage/movies/.radarr"},
                    "tg_bot": {"savePath": "/shows_downloads"}}
        if path == "/api/v2/app/preferences":
            return {"save_path": "/downloads", "temp_path": "/shows_downloads/.incoming"}
        if path == "/api/v2/torrents/info":
            return [{"hash": "a" * 40, "name": "Show.S01E01", "save_path": "/shows_downloads/.tv-sonarr"},
                    {"hash": "b" * 40, "name": "Movie", "save_path": "/storage/movies/.radarr/sub"},
                    {"hash": "c" * 40, "name": "Bot", "save_path": "/shows_downloads"}]
        self.sent.append((path, form))


class QbitSteps(unittest.TestCase):
    def test_categories_prefs_and_torrents_follow(self):
        moves = [("/storage/shows/.tv-sonarr", "/storage/tv-sonarr"),
                 ("/storage/movies/.radarr", "/storage/radarr"),
                 ("/storage/shows/.incoming", "/storage/incoming")]
        steps = dict((ep_form[0] + " " + str(sorted(ep_form[1].items())), what)
                     for what, ep_form in mh.qbit_steps(FakeQbit(), moves, mh.path_map()))
        flat = list(steps)
        self.assertTrue(any("editCategory" in k and "/storage/tv-sonarr" in k and "tv-sonarr" in k for k in flat))
        self.assertTrue(any("editCategory" in k and "/storage/radarr" in k for k in flat))
        self.assertFalse(any("tg_bot" in k for k in flat))           # the library itself stays
        self.assertTrue(any("setPreferences" in k and "/storage/incoming" in k for k in flat))
        self.assertFalse(any("save_path" in k for k in flat))        # /downloads isn't hidden
        self.assertTrue(any("setLocation" in k and "a" * 40 in k and "/storage/tv-sonarr'" in k for k in flat))
        self.assertTrue(any("setLocation" in k and "b" * 40 in k and "/storage/radarr/sub" in k for k in flat))
        self.assertFalse(any("c" * 40 in k for k in flat))


    def test_torrent_added_meanwhile_is_moved_too(self):
        class Growing(FakeQbit):   # a torrent turns up while the categories are being changed
            def call(self, path, form=None):
                out = super().call(path, form)
                if path == "/api/v2/torrents/info" and any(p.endswith("editCategory") for p, _ in self.sent):
                    out = out + [{"hash": "d" * 40, "name": "New", "save_path": "/shows_downloads/.tv-sonarr"}]
                return out
        qb = Growing()
        moves = [("/storage/shows/.tv-sonarr", "/storage/tv-sonarr")]
        with mock.patch("builtins.print"):
            mh.apply_qbit_steps(qb, moves)
        sent = [p for p, _ in qb.sent]
        self.assertLess(max(i for i, p in enumerate(sent) if p.endswith("editCategory")),
                        min(i for i, p in enumerate(sent) if p.endswith("setLocation")))
        moved = " ".join(f["hashes"] for p, f in qb.sent if p.endswith("setLocation"))
        self.assertIn("d" * 40, moved)
        self.assertIn("a" * 40, moved)

if __name__ == "__main__":
    unittest.main()
