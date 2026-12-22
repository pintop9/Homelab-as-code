"""📂 Downloads added outside the bot are moved into Movies/Shows (library_sort.py).

qBittorrent's default folder (/downloads = /mnt/HDD/downloads) isn't mounted in Plex or
Jellyfin, so anything added from its web UI or another app couldn't be played.
"""
import os
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import library_sort as ls
import torrent2

GB = 1024 ** 3


def T(h, name, save_path="/downloads", state="downloading", progress=0.3, category="", tags="", **kw):
    return dict(hash=h * 40, name=name, save_path=save_path, state=state, progress=progress,
                category=category, tags=tags, size=2 * GB, **kw)


class FakeQbit:
    def __init__(self, torrents, files):
        self.torrents = torrents
        self.file_map = files
        self.moves = []
        self.files_calls = []

    def downloads(self, *, category=""):
        return self.torrents

    def files(self, h):
        self.files_calls.append(h)
        return self.file_map.get(h, [])

    def set_location(self, hashes, location):
        self.moves.append((list(hashes), location))
        for t in self.torrents:
            if t["hash"] in hashes:
                t["save_path"] = location


def vid(name, size=GB):
    return {"name": name, "size": size}


class Base(unittest.TestCase):
    def setUp(self):
        for p in (patch.object(ls, "room_for", return_value=True),
                  patch.object(torrent2, "QBIT_MOVIES_PATH", "/movies_downloads"),
                  patch.object(torrent2, "QBIT_SHOWS_PATH", "/shows_downloads"),
                  patch.object(torrent2, "QBIT_CATEGORY", "tg_bot"),
                  patch.object(torrent2, "QBIT_TAG", "tg-bot")):
            p.start()
            self.addCleanup(p.stop)


class Decide(Base):
    def test_default_folder_is_outside_the_library(self):
        self.assertFalse(ls.in_library("/downloads"))
        self.assertFalse(ls.in_library("/downloads/manual"))

    def test_library_and_pool_paths_are_inside(self):
        for p in ("/movies_downloads", "/shows_downloads/Show", "/storage/movies", "/storage/Giant/x"):
            self.assertTrue(ls.in_library(p), p)

    def test_bot_and_arr_torrents_are_left_alone(self):
        self.assertIn("bot", ls.skip_reason(T("a", "x", category="tg_bot"), {}))
        self.assertIn("bot", ls.skip_reason(T("a", "x", tags="hd, tg-bot"), {}))
        self.assertIn("Sonarr", ls.skip_reason(T("a", "x", category="tv-sonarr"), {}))
        self.assertIn("Sonarr", ls.skip_reason(T("a", "x", category="Radarr"), {}))
        self.assertIn("tagged", ls.skip_reason(T("a", "x", tags="no-library"), {}))

    def test_waits_for_the_file_list(self):
        self.assertEqual(ls.skip_reason(T("a", "x", state="metaDL"), {}), "not ready")
        self.assertEqual(ls.skip_reason(T("a", "x", state="moving"), {}), "not ready")

    def test_acts_once_per_torrent(self):
        t = T("a", "x")
        self.assertEqual(ls.skip_reason(t, {}), "")
        self.assertEqual(ls.skip_reason(t, {t["hash"]: {}}), "already handled")

    def test_show_or_movie(self):
        self.assertEqual(ls.kind_of("Ted.Lasso.S02.1080p", [vid("a.mkv")]), "show")
        self.assertEqual(ls.kind_of("Some Show Season 1", [vid("a.mkv")]), "show")
        self.assertEqual(ls.kind_of("Pack", [vid("Pack/x.S01E01.mkv"), vid("Pack/x.S01E02.mkv")]), "show")
        self.assertEqual(ls.kind_of("Dune.Part.Two.2024.2160p", [vid("Dune.mkv")]), "movie")
        self.assertEqual(ls.kind_of("Alien 1979", [vid("Alien.avi")]), "movie")

    def test_samples_and_non_video_dont_count(self):
        files = [vid("a/sample.mkv", 10 * 1024 * 1024), vid("a/readme.nfo"), vid("a/cover.jpg")]
        self.assertEqual(ls.videos(files), [])
        self.assertEqual(len(ls.videos([vid("a/movie.AVI")])), 1)

    def test_host_path_of_library_links(self):
        self.assertEqual(ls._host("/movies_downloads/Dune/Dune.mkv"), "/storage/movies/Dune/Dune.mkv")
        self.assertEqual(ls._host("/shows_downloads"), "/storage/shows")
        self.assertEqual(ls._host("/storage/shows/X"), "/storage/shows/X")


class Round(Base):
    def run_round(self, qb, state=None):
        state = state if state is not None else {"handled": {}}
        return ls.sort_round(qb, state), state

    def test_moves_movie_and_show_from_default_folder(self):
        qb = FakeQbit([T("a", "Dune.Part.Two.2024.1080p"), T("b", "The.Bear.S03.1080p")],
                      {"a" * 40: [vid("Dune/Dune.mkv")], "b" * 40: [vid("Bear/e1.mkv")]})
        res, st = self.run_round(qb)
        self.assertEqual(sorted(qb.moves), [(["a" * 40], "/movies_downloads"), (["b" * 40], "/shows_downloads")])
        self.assertEqual({m["kind"] for m in res["moved"]}, {"movie", "show"})
        self.assertEqual(st["handled"]["a" * 40]["from"], "/downloads")

    def test_leaves_bot_arr_library_and_non_video_alone(self):
        qb = FakeQbit([T("a", "x", category="tg_bot"), T("b", "y", category="radarr"),
                       T("c", "z", save_path="/movies_downloads"), T("d", "Ubuntu ISO")],
                      {"d" * 40: [vid("ubuntu.iso", 5 * GB)]})
        res, st = self.run_round(qb)
        self.assertEqual(qb.moves, [])
        self.assertEqual(qb.files_calls, ["d" * 40])          # file list only for real candidates
        self.assertEqual(st["handled"]["d" * 40]["action"], "no video")
        qb.files_calls.clear()
        self.run_round(qb, st)
        self.assertEqual(qb.files_calls, [])                  # not asked again

    def test_moved_back_by_hand_stays(self):
        qb = FakeQbit([T("a", "Dune 2024")], {"a" * 40: [vid("Dune.mkv")]})
        _, st = self.run_round(qb)
        qb.torrents[0]["save_path"] = "/downloads"
        qb.moves.clear()
        self.run_round(qb, st)
        self.assertEqual(qb.moves, [])

    def test_caps_moves_per_round(self):
        ts = [T(chr(97 + i), f"Movie {i} 2020") for i in range(8)]
        qb = FakeQbit(ts, {t["hash"]: [vid("m.mkv")] for t in ts})
        with patch.object(ls, "MAX_PER_ROUND", 3):
            res, st = self.run_round(qb)
            self.assertEqual(len(qb.moves), 3)
            self.run_round(qb, st)
            self.assertEqual(len(qb.moves), 6)

    def test_no_room_means_no_move(self):
        qb = FakeQbit([T("a", "Dune 2024")], {"a" * 40: [vid("Dune.mkv")]})
        with patch.object(ls, "room_for", return_value=False):
            res, st = self.run_round(qb)
        self.assertEqual(qb.moves, [])
        self.assertTrue(res["skipped"])
        self.assertNotIn("a" * 40, st["handled"])             # tried again next round

    def test_plex_scan_once_when_finished(self):
        t = T("a", "Dune 2024")
        qb = FakeQbit([t], {"a" * 40: [vid("Dune/Dune.mkv")]})
        _, st = self.run_round(qb)
        calls = []
        with patch("mediamounts.PLEX_TOKEN", "tok"), \
                patch("mediamounts.scan_host_path", side_effect=lambda p: (calls.append(p), (True, "ok"))[1]):
            self.run_round(qb, st)                            # still downloading: no scan
            self.assertEqual(calls, [])
            t.update(progress=1.0, state="uploading", content_path="/movies_downloads/Dune")
            res, _ = self.run_round(qb, st)
            self.run_round(qb, st)
        self.assertEqual(calls, ["/storage/movies/Dune"])
        self.assertEqual(res["scanned"], ["Dune 2024"])

    def test_single_file_scans_its_folder(self):
        t = T("a", "Dune.2024.mkv", progress=1.0, state="uploading")
        qb = FakeQbit([t], {"a" * 40: [vid("Dune.2024.mkv")]})
        calls = []
        with patch("mediamounts.PLEX_TOKEN", "tok"), \
                patch("mediamounts.scan_host_path", side_effect=lambda p: (calls.append(p), (True, "ok"))[1]):
            _, st = self.run_round(qb)
            self.assertEqual(calls, [])                       # list was read before the move
            t["content_path"] = "/movies_downloads/Dune.2024.mkv"
            self.run_round(qb, st)
        self.assertEqual(calls, ["/storage/movies"])

    def test_files_error_is_reported_and_retried(self):
        class Broken(FakeQbit):
            def files(self, h):
                raise RuntimeError("boom")
        qb = Broken([T("a", "Dune 2024")], {})
        res, st = self.run_round(qb)
        self.assertTrue(res["errors"])
        self.assertNotIn("a" * 40, st["handled"])


class Switch(Base):
    def test_switch_moves_to_the_other_library(self):
        with tempfile.TemporaryDirectory() as d, patch.object(ls, "STATE_FILE", os.path.join(d, "s.json")):
            qb = FakeQbit([T("a", "Pack 2024")], {"a" * 40: [vid("x.mkv")]})
            ls.sort_round(qb)
            self.assertEqual(qb.moves[-1][1], "/movies_downloads")
            ok, msg = ls.switch("a" * 16, qb)
            self.assertTrue(ok)
            self.assertEqual(qb.moves[-1], (["a" * 40], "/shows_downloads"))
            self.assertEqual(ls.load_state()["handled"]["a" * 40]["kind"], "show")
            ok, _ = ls.switch("f" * 16, qb)
            self.assertFalse(ok)

    def test_report_has_a_switch_button_per_move(self):
        text, kb = ls.report({"moved": [{"hash": "a" * 40, "name": "Dune", "kind": "movie"}],
                              "skipped": [], "errors": []})
        self.assertIn("Dune", text)
        self.assertEqual(kb.inline_keyboard[0][0].callback_data, "ls:sw:" + "a" * 16)
        self.assertLessEqual(len(kb.inline_keyboard[0][0].callback_data), 64)


class RoomFor(unittest.TestCase):
    def check(self, free, size=2 * GB):
        with patch("media_host.on_media", return_value=False), \
                patch.object(ls.os.path, "isdir", return_value=True), \
                patch.object(ls.shutil, "disk_usage", return_value=SimpleNamespace(total=0, used=0, free=free)):
            return ls.room_for({"size": size}, "/movies_downloads")

    def test_enough_space(self):
        self.assertTrue(self.check(10 * GB))

    def test_keeps_a_margin(self):
        self.assertFalse(self.check(3 * GB))


if __name__ == "__main__":
    unittest.main()
