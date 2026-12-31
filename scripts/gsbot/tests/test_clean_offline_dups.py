"""/clean's Remote (offsite box copies) and Local (Pi qBittorrent) site-tag sections, the copy it keeps of a
duplicate, and Sonarr/Radarr paths under /storage (cleanup.py, brokenfiles.py)."""
import os
import tempfile
import unittest
from unittest.mock import patch

import brokenfiles
import cleanup as cl

M, S = "/storage/movies", "/storage/shows"
MB = 1024 * 1024


class RemoteLocal(unittest.TestCase):
    def setUp(self):
        p = patch("brokenfiles.host_path", side_effect=lambda x: x)
        p.start()
        self.addCleanup(p.stop)

    def test_local_off_is_left_out_no_skip_lines(self):
        path = f"{S}/www.uindex.com - Show.S01/www.uindex.com - Show.S01E01.mkv"
        plan = cl.tag_renames([[path, 0]], None, set())
        self.assertEqual((plan[0]["do"], plan[0]["where"]), ("file", "library"))

    def test_local_on_renames_through_qbittorrent(self):
        top = f"{S}/www.uindex.com - Show.S01"
        plan = cl.tag_renames([[f"{top}/www.uindex.com - Show.S01E01.mkv", 0]],
                              [{"hash": "aa", "save_path": S, "content_path": top}], set())
        self.assertEqual((plan[0]["do"], plan[0]["where"]), ("torrent", "local"))

    def test_offsite_copy_is_remote(self):
        top = f"{M}/www.uindex.com - Film.2020"
        copies = [{"hash": "bb", "path": top}]
        plan = {i["path"]: i for i in cl.tag_renames([[top, 1], [f"{top}/www.uindex.com - Film.2020.mkv", 0]],
                                                      None, set(), copies)}
        self.assertEqual((plan[top]["do"], plan[top]["where"], plan[top]["copy_top"]), ("offsite", "remote", True))
        inner = plan[f"{top}/www.uindex.com - Film.2020.mkv"]
        self.assertEqual((inner["do"], inner["copy_top"]), ("offsite", False))

    def test_text_has_sections_and_hides_empty_ones(self):
        tags = [{"path": f"{M}/www.uindex.com - Film.2020", "new": "Film.2020", "dir": True, "do": "offsite", "where": "remote"},
                {"path": f"{S}/A/www.uindex.com - " + "A.Knight.of.the.Seven.Kingdoms.S01E02.1080p.HEVC.x265-MeGust.mkv",
                 "new": "A.Knight.of.the.Seven.Kingdoms.S01E02.1080p.HEVC.x265-MeGust.mkv", "dir": False,
                 "do": "file", "where": "library"}]
        text = cl.library_text({"dups": [], "junk": [], "dirs": [], "tags": tags, "seen": 2})
        self.assertIn("Remote", text)
        self.assertIn("Library", text)
        self.assertNotIn("Local", text)
        self.assertIn("✂️ <code>www.uindex.com - </code> → removed", text)    # only the change shows

    def test_name_change(self):
        self.assertEqual(cl.name_change("Avatar.S01E01.x264-ION10[eztv.io].mp4", "Avatar.S01E01.x264-ION10.mp4"),
                         ("[eztv.io]", ""))
        self.assertEqual(cl.name_change("www.UIndex.org - Dune.2021.mkv", "Dune.2021.mkv"), ("www.UIndex.org - ", ""))
        self.assertEqual(cl.name_change("Dune  [YTS.MX] 2021", "Dune 2021"), (" [YTS.MX] ", ""))
        self.assertEqual(cl.name_change("aXb", "aYb"), ("X", "Y"))


class SyncRecord(unittest.TestCase):
    def test_moves_only_the_matching_record(self):
        with tempfile.TemporaryDirectory() as d:
            sf = os.path.join(d, "state.json")
            import json
            json.dump({"synced": {"bb": {"path": "/x/old"}, "cc": {"path": "/x/other"}}, "usage": None}, open(sf, "w"))
            self.assertEqual(cl.move_sync_records([("bb", "/x/old", "/x/new"), ("cc", "/x/nope", "/x/z")], sf), 1)
            st = json.load(open(sf))
            self.assertEqual(st["synced"]["bb"]["path"], "/x/new")
            self.assertEqual(st["synced"]["cc"]["path"], "/x/other")

    def test_busy_sync_lock_leaves_every_copy_alone(self):
        top = f"{M}/www.uindex.com - Film.2020"
        items = [{"path": f"{top}/www.uindex.com - Film.2020.mkv", "new": "Film.2020.mkv", "dir": False,
                  "do": "offsite", "copy_hash": "bb", "copy_top": False},
                 {"path": top, "new": "Film.2020", "dir": True, "do": "offsite", "copy_hash": "bb", "copy_top": True}]
        with patch.object(cl, "_sync_lock", return_value=None), patch.object(cl, "_media") as media:
            res = cl.rename_tagged(items)
        media.assert_not_called()
        self.assertEqual(res["done"], [])
        self.assertEqual(len(res["failed"]), 2)
        self.assertIn("offsite box sync", res["failed"][0][1])

    def test_missing_state_folder_is_no_crash(self):
        import torrent2
        with patch.object(torrent2, "OFFSITE_SYNC_STATE", "/nonexistent/dir/state.json"):
            self.assertIsNone(cl._sync_lock())

    def test_rename_then_record_moved_under_the_lock(self):
        item = {"path": f"{M}/www.uindex.com - Film.2020", "new": "Film.2020", "dir": True,
                "do": "offsite", "copy_hash": "bb", "copy_top": True}
        lock = tempfile.TemporaryFile()
        new = f"{M}/Film.2020"
        with patch.object(cl, "_sync_lock", return_value=lock), \
                patch.object(cl, "_media", return_value={"done": [[item["path"], new]], "failed": []}), \
                patch.object(cl, "move_sync_records") as mv, patch("brokenfiles.rescan"):
            res = cl.rename_tagged([item])
        mv.assert_called_once_with([("bb", item["path"], new)])
        self.assertEqual(res["done"], [[item["path"], new]])
        self.assertTrue(lock.closed)


def f(path, size=1000 * MB, mtime=1.0):
    return {"path": path, "size": size, "mtime": mtime, "nlink": 1, "year": ""}


class KeepPick(unittest.TestCase):
    HOME = f"{M}/Harry Potter and the Sorcerer's Stone (2001)"
    SMALL = f"{HOME}/Harry.Potter.and.the.Sorcerers.Stone.2001.1080p.BrRip.x264.YIFY.mp4"
    BIG_IN = f"{HOME}/Harry.Potter.and.the.Sorcerers.Stone.2001.4K.UHD.2160p.REMUX.mkv"

    def tracked(self, p):
        return {"app": "radarr", "file_id": 9} if p == self.SMALL else None

    def test_same_size_nothing_tracked_keeps_the_copy_in_a_sonarr_folder(self):
        season = f"{S}/Fauda/Season 5/Fauda.S05E10.2160p.WEB-DL.mkv"
        pack = f"{S}/Fauda.S05.2160p.WEB-DL/Fauda.S05E10.2160p.WEB-DL.mkv"
        keep, extras = cl.plan_group([f(season, mtime=1.0), f(pack, mtime=2.0)], lambda p: None, {f"{S}/Fauda"})
        self.assertEqual(keep["path"], season)
        self.assertEqual(extras[0]["path"], pack)

    def test_radarrs_copy_deleted_then_radarr_rescans_the_folder_of_the_kept_copy(self):
        keep, extras = cl.plan_group([f(self.SMALL, 1200 * MB), f(self.BIG_IN, 72000 * MB)], self.tracked, {self.HOME})
        self.assertEqual(keep["path"], self.BIG_IN)
        extras[0]["do"] = "arr"
        calls = []
        import arr_watchlist
        with patch.object(arr_watchlist, "call", side_effect=lambda app, path, method="GET", body=None: calls.append((path, body))), \
                patch.object(cl, "_arr_folders", return_value={self.HOME: ("radarr", 42)}), \
                patch("brokenfiles.rescan"):
            res = cl.delete_dups([{"keep": keep, "extras": extras}])
        self.assertEqual(res["deleted"], [self.SMALL])
        self.assertEqual(calls, [("/api/v3/moviefile/9", None), ("/api/v3/command", {"name": "RescanMovie", "movieId": 42})])


class RadarrRepoint(unittest.TestCase):
    def test_kept_copy_outside_radarrs_folder_becomes_the_movies_folder(self):
        home = f"{M}/Harry Potter and the Philosopher's Stone (2001)"
        small = f"{home}/HP.2001.1080p.YIFY.mp4"
        big = f"{M}/HP.2001.2160p.REMUX/HP.2001.2160p.REMUX.mkv"
        keep = {"path": big, "size": 72000 * MB, "do": "file", "arr": None}
        extra = {"path": small, "size": 1200 * MB, "do": "arr", "arr": {"app": "radarr", "file_id": 9, "ids": [5]}}
        calls = []
        import arr_watchlist

        def call(app, path, method="GET", body=None, **kw):
            calls.append((method, path, body and body.get("path") or body and body.get("name")))
            return {"id": 5, "path": "/movies/Harry Potter and the Philosopher's Stone (2001)"} if method == "GET" else {}
        with patch.object(arr_watchlist, "call", side_effect=call), \
                patch.object(cl, "_arr_folders", return_value={home: ("radarr", 5)}), patch("brokenfiles.rescan"):
            res = cl.delete_dups([{"keep": keep, "extras": [extra]}])
        self.assertEqual(res["failed"], [])
        self.assertIn(("PUT", "/api/v3/movie/5?moveFiles=false", "/movies/HP.2001.2160p.REMUX"), calls)
        self.assertEqual(calls[-1], ("POST", "/api/v3/command", "RescanMovie"))

    def test_never_points_at_the_library_root(self):
        self.assertFalse(cl.repoint_movie(5, M))


class ArrUnderStorage(unittest.TestCase):
    def setUp(self):
        brokenfiles._ARR_MOUNTS.clear()
        brokenfiles._ARR_CACHE.clear()
        self.addCleanup(brokenfiles._ARR_MOUNTS.clear)
        self.addCleanup(brokenfiles._ARR_CACHE.clear)

    def test_sonarr_show_kept_under_storage_is_found(self):
        import arr_watchlist
        host = f"{S}/Fauda/Season 5/Fauda.S05E10.mkv"
        api = {"/api/v3/series": [{"id": 3, "path": "/storage/shows/Fauda", "title": "Fauda"}],
               "/api/v3/episodefile?seriesId=3": [{"id": 77, "path": "/storage/shows/Fauda/Season 5/Fauda.S05E10.mkv"}]}
        with patch("mediamounts.inspect", return_value=(True, [{"Destination": "/shows", "Source": S},
                                                               {"Destination": "/storage", "Source": "/storage"}], "")), \
                patch.object(arr_watchlist, "api_key", return_value="k"), \
                patch.object(arr_watchlist, "call", side_effect=lambda app, path, **kw: api.get(path, [])):
            hit = brokenfiles.arr_lookup(host)
            self.assertEqual(hit["file_id"], 77)
            self.assertEqual(cl._arr_folders(), {f"{S}/Fauda": ("sonarr", 3)})


if __name__ == "__main__":
    unittest.main()
