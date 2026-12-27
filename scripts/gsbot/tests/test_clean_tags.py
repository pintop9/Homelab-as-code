"""/clean's site-tag pass: finds "www.UIndex.com - …" names and renames them (cleanup.py)."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import cleanup as cl

S, M = "/storage/shows", "/storage/movies"


def run_script(script, args):
    p = subprocess.run([sys.executable, "-", json.dumps(args)], input=script, capture_output=True, text=True)
    return json.loads(p.stdout.strip().splitlines()[-1])


class NewName(unittest.TestCase):
    def test_strips_the_tag_and_keeps_the_extension(self):
        self.assertEqual(cl.new_name("www.UIndex.com - Dune.2021.1080p.mkv", False), "Dune.2021.1080p.mkv")
        self.assertEqual(cl.new_name("www.uindex.com.Dune.2021.mkv", False), "Dune.2021.mkv")
        self.assertEqual(cl.new_name("www.UIndex.org    -    Oppenheimer.2023", True), "Oppenheimer.2023")
        self.assertEqual(cl.new_name("[EZTVx.to] Show.S01E01.en.srt", False), "Show.S01E01.en.srt")

    def test_leaves_names_it_would_empty_or_not_change(self):
        self.assertEqual(cl.new_name("www.uindex.com.mkv", False), "")
        self.assertEqual(cl.new_name("Dune.2021.mkv", False), "")
        self.assertEqual(cl.new_name("Reindex (2020)", True), "")


def tor(save, content, h="abc"):
    return {"hash": h, "save_path": save, "content_path": content}


class Plan(unittest.TestCase):
    def test_deepest_first_and_who_renames(self):
        folder = f"{M}/www.UIndex.com - Dune 2021"
        tagged = [[folder, 1], [f"{folder}/www.UIndex.com - Dune 2021.mkv", 0],
                  [f"{M}/Arr Movie (2020)/www.uindex.com - Arr.Movie.2020.mkv", 0],
                  [f"{M}/www.uindex.com - Seeding.2019", 1]]
        torrents = [tor(M, f"{M}/www.uindex.com - Seeding.2019")]
        with patch("brokenfiles.host_path", side_effect=lambda p: p):
            plan = cl.tag_renames(tagged, torrents, {f"{M}/Arr Movie (2020)"})
        by = {os.path.basename(i["path"]): i for i in plan}
        self.assertLess(plan.index(by["www.UIndex.com - Dune 2021.mkv"]), plan.index(by["www.UIndex.com - Dune 2021"]))
        self.assertEqual(by["www.UIndex.com - Dune 2021"]["do"], "file")
        self.assertEqual(by["www.UIndex.com - Dune 2021"]["new"], "Dune 2021")
        arr = by["www.uindex.com - Arr.Movie.2020.mkv"]
        self.assertEqual((arr["do"], arr["arr_dir"]), ("arr", f"{M}/Arr Movie (2020)"))
        t = by["www.uindex.com - Seeding.2019"]
        self.assertEqual((t["do"], t["old_rel"], t["new_rel"]),
                         ("torrent", "www.uindex.com - Seeding.2019", "Seeding.2019"))

    def test_skips_arr_folders_unknown_owners_and_clashes(self):
        tagged = [[f"{S}/www.uindex.com - Show", 1], [f"{M}/A/www.uindex.com - X.mkv", 0],
                  [f"{M}/A/[www.uindex.com] X.mkv", 0]]
        with patch("brokenfiles.host_path", side_effect=lambda p: p):
            plan = cl.tag_renames(tagged, [], {f"{S}/www.uindex.com - Show"})
            whys = sorted(i.get("why", i["do"]) for i in plan)
            self.assertEqual(whys, ["Sonarr/Radarr's own folder", "file", "two names would become one"])
            unknown = cl.tag_renames([[f"{M}/www.uindex.com - Y", 1]], [], None)
            self.assertEqual(unknown[0]["do"], "skip")            # can't tell if Radarr owns it
            no_qbit = cl.tag_renames([[f"{M}/A/www.uindex.com - Z.mkv", 0]], None, set())
            self.assertEqual(no_qbit[0]["do"], "file")             # the Pi's qBittorrent is off: left out


    def test_never_moves_a_folder_holding_torrent_or_arr_files(self):
        top = f"{M}/www.uindex.com - Pack"
        with patch("brokenfiles.host_path", side_effect=lambda p: p):
            plan = cl.tag_renames([[top, 1]], [tor(f"{top}/sub", f"{top}/sub/Film.2020")], set())
            self.assertEqual(plan[0].get("why"), "holds a torrent's files")
            plan = cl.tag_renames([[top, 1]], [], {f"{top}/Film (2020)"})
            self.assertEqual(plan[0].get("why"), "holds Sonarr/Radarr folders")


class Scripts(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.join(self.tmp.name, "movies")
        self.addCleanup(self.tmp.cleanup)

    def make(self, rel):
        p = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        open(p, "w").close()
        return p

    def test_scan_lists_tagged_names(self):
        f = self.make("www.UIndex.com - Dune 2021/www.UIndex.com - Dune 2021.mkv")
        self.make("Clean (2020)/Clean (2020).mkv")
        self.make(".seedbox-incoming/www.uindex.com - Hidden.mkv")
        out = run_script(cl.SCAN_PY, {"roots": [self.root], "video": list(cl.VIDEO_EXTS), "junk": list(cl.JUNK_EXTS),
                                      "min": 1, "sample_max": 0, "part_age": 0, "tag": cl.TAG_HINT})
        self.assertEqual(sorted(out["tagged"]), sorted([[os.path.dirname(f), 1], [f, 0]]))

    def test_rename_deepest_first_refuses_taken_and_outside(self):
        f = self.make("www.uindex.com - D/www.uindex.com - D.mkv")
        d = os.path.dirname(f)
        taken = self.make("B/www.uindex.com - B.mkv")
        self.make("B/B.mkv")
        pairs = [[f, os.path.join(d, "D.mkv")], [d, os.path.join(self.root, "D")],
                 [taken, os.path.join(os.path.dirname(taken), "B.mkv")], ["/etc/hosts", "/etc/hosts2"]]
        res = run_script(cl.RENAME_PY, {"roots": [self.root], "pairs": pairs})
        self.assertEqual(len(res["done"]), 2)
        self.assertTrue(os.path.exists(os.path.join(self.root, "D", "D.mkv")))
        self.assertTrue(os.path.exists(taken))
        self.assertEqual(len(res["failed"]), 2)


class Apply(unittest.TestCase):
    def test_torrent_through_qbit_others_on_drive_then_rescans(self):
        items = [{"path": f"{M}/www.uindex.com - T", "new": "T", "dir": True, "do": "torrent", "hash": "h",
                  "old_rel": "www.uindex.com - T", "new_rel": "T"},
                 {"path": f"{M}/A (2020)/www.uindex.com - A.mkv", "new": "A.mkv", "dir": False, "do": "arr",
                  "arr_dir": f"{M}/A (2020)"},
                 {"path": f"{M}/x", "new": "y", "dir": False, "do": "skip", "why": "no"}]
        calls = []

        class QB:
            def _call(self, path, form):
                calls.append((path, form))

            def files(self, h):
                return [{"name": "www.uindex.com - T/T.mkv"}]

        def media(script, args):
            return {"done": [list(p) for p in args["pairs"]], "failed": []}
        with patch("torrent2._get_qbit", return_value=QB()), patch.object(cl, "_media", side_effect=media), \
                patch.object(cl, "_arr_folders", return_value={f"{M}/A (2020)": ("radarr", 7)}), \
                patch("arr_watchlist.call") as arr_call, patch("brokenfiles.rescan") as rescan:
            res = cl.rename_tagged(items)
        self.assertEqual(calls, [("/api/v2/torrents/renameFolder",
                                  {"hash": "h", "oldPath": "www.uindex.com - T", "newPath": "T"})])
        self.assertEqual(len(res["done"]), 2)
        arr_call.assert_called_once_with("radarr", "/api/v3/command", method="POST",
                                         body={"name": "RescanMovie", "movieId": 7})
        rescan.assert_called_once()

    def _run(self, items, qb):
        def media(script, args):
            return {"done": [list(p) for p in args["pairs"]], "failed": []}
        with patch("torrent2._get_qbit", return_value=qb), patch.object(cl, "_media", side_effect=media) as m, \
                patch.object(cl, "_arr_folders", return_value={}), patch("arr_watchlist.call"), \
                patch("brokenfiles.rescan"), patch.object(cl.time, "sleep"):
            return cl.rename_tagged(items), m

    def test_uses_the_torrent_that_lists_the_file_and_drive_when_none_does(self):
        """#293: a season pack saved in the show's folder covers every file there; only the
        files it lists go through qBittorrent, the others are renamed on the drive."""
        show = f"{S}/Avatar (2005)"
        pack = {"hash": "pack", "save_path": S, "content_path": show}
        ep = {"hash": "ep", "save_path": show, "content_path": f"{show}/Avatar.S01E02[eztv.io].mkv"}
        tagged = [[f"{show}/Avatar.S01E01[eztv.io].mkv", 0], [f"{show}/Avatar.S01E02[eztv.io].mkv", 0],
                  [f"{show}/Avatar.S01E03[eztv.io].mkv", 0]]
        with patch("brokenfiles.host_path", side_effect=lambda p: p):
            plan = cl.tag_renames(tagged, [pack, ep], {show})
        self.assertTrue(all(i["do"] == "torrent" for i in plan))
        calls = []

        class QB:
            def _call(self, path, form):
                calls.append((path, form))

            def files(self, h):
                return {"pack": [{"name": "Avatar (2005)/Avatar.S01E01[eztv.io].mkv"}],
                        "ep": [{"name": "Avatar.S01E02[eztv.io].mkv"}]}[h]
        res, media = self._run(plan, QB())
        self.assertEqual(sorted((c[1]["hash"], c[1]["oldPath"]) for c in calls),
                         [("ep", "Avatar.S01E02[eztv.io].mkv"), ("pack", "Avatar (2005)/Avatar.S01E01[eztv.io].mkv")])
        self.assertEqual(media.call_args[0][1]["pairs"],
                         [[f"{show}/Avatar.S01E03[eztv.io].mkv", f"{show}/Avatar.S01E03.mkv"]])
        self.assertEqual((len(res["done"]), res["failed"]), (3, []))

    def test_a_magnet_without_files_owns_nothing(self):
        """#293: a torrent still fetching its file list has a save folder but no content path;
        it must not claim every file in the library."""
        stuck = {"hash": "m", "save_path": "/shows_downloads", "content_path": ""}
        path = f"{S}/Show/Show.S01E01[EZTVx.to].mkv"
        with patch("brokenfiles.host_path", side_effect=lambda p: p.replace("/shows_downloads", S)):
            plan = cl.tag_renames([[path, 0]], [stuck], {f"{S}/Show"})
        self.assertEqual(plan[0]["do"], "arr")

    def test_shows_qbittorrents_reason_and_keeps_unlisted_folders(self):
        top = f"{M}/www.uindex.com - P"
        items = [{"path": f"{top}/www.uindex.com - P.mkv", "new": "P.mkv", "dir": False, "do": "torrent",
                  "hash": "h", "old_rel": "www.uindex.com - P/www.uindex.com - P.mkv",
                  "new_rel": "www.uindex.com - P/P.mkv", "cands": [{"hash": "h", "save": M}]},
                 {"path": f"{M}/www.uindex.com - Q", "new": "Q", "dir": True, "do": "torrent", "hash": "h",
                  "old_rel": "www.uindex.com - Q", "new_rel": "Q", "cands": [{"hash": "h", "save": M}]}]

        class QB:
            def _call(self, path, form):
                raise RuntimeError(f"{path} failed (HTTP 409): The file already exists: 'x'.")

            def files(self, h):
                return [{"name": "www.uindex.com - P/www.uindex.com - P.mkv"}]
        res, _m = self._run(items, QB())
        self.assertEqual(sorted(w for _p, w in res["failed"]),
                         ["no torrent lists this folder, left as it is", "that name is taken"])
        self.assertEqual(cl.qbit_why(RuntimeError("/x failed (HTTP 409): No such file: 'a.mkv'.")),
                         "No such file: 'a.mkv'.")

    def test_folder_waits_for_its_files_renames(self):
        top = f"{M}/www.uindex.com - R"
        items = [{"path": f"{top}/www.uindex.com - R.mkv", "new": "R.mkv", "dir": False, "do": "torrent",
                  "hash": "h", "old_rel": "", "new_rel": "", "cands": [{"hash": "h", "save": M}]},
                 {"path": top, "new": "R", "dir": True, "do": "torrent", "hash": "h", "old_rel": "",
                  "new_rel": "", "cands": [{"hash": "h", "save": M}]}]
        names = ["www.uindex.com - R/www.uindex.com - R.mkv"]
        reads = []

        class QB:
            def _call(self, path, form):
                if path.endswith("renameFile"):
                    names[0] = form["newPath"]

            def files(self, h):
                reads.append(h)
                return [{"name": "www.uindex.com - R/www.uindex.com - R.mkv"}] if len(reads) < 3 \
                    else [{"name": names[0]}]
        res, _m = self._run(items, QB())
        self.assertEqual(len(res["done"]), 2)
        self.assertEqual(len(reads), 3)        # one listing, then the wait saw the new name on its 2nd read

    def test_ask_only_when_something_to_rename(self):
        self.assertIsNone(cl._ask("tag", {"lib": {"tags": [{"do": "skip"}]}}))
        text, _kb = cl._ask("tag", {"lib": {"tags": [{"do": "torrent"}, {"do": "file"}]}})
        self.assertIn("Rename these 2 files and folders", text)
        self.assertIn("keep seeding", text)


if __name__ == "__main__":
    unittest.main()
