"""📂 One folder per show (showfolders.py, /clean's split shows, the renamer's show folder).
Jellyfin makes one show per top folder of the Shows library, so a season pack saved there as its own
folder showed as a second box for the same show."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import cleanup as cl
import showfolders as sf

S = "/storage/shows"


def run_script(script, args):
    p = subprocess.run([sys.executable, "-", json.dumps(args)], input=script, capture_output=True, text=True)
    return json.loads(p.stdout.strip().splitlines()[-1])


class Keys(unittest.TestCase):
    def test_release_folder_and_sonarr_folder_are_the_same_show(self):
        self.assertEqual(sf.show_key("Jujutsu.Kaisen.S02.1080p.NF.WEB-DL"), ("jujutsu kaisen", None))
        self.assertEqual(sf.show_key("Jujutsu Kaisen (2020)"), ("jujutsu kaisen", "2020"))
        self.assertTrue(sf.same_show("JUJUTSU KAISEN", "Jujutsu Kaisen (2020)"))
        self.assertTrue(sf.same_show("The.Studio.2025.S01.1080p", "The Studio (2025)"))
        self.assertTrue(sf.same_show("[TGx] Fauda S04 COMPLETE", "Fauda (2015)"))
        self.assertTrue(sf.same_show("www.UIndex.org    -    The.Studio.S01E02.mkv", "The Studio"))

    def test_different_years_or_countries_are_different_shows(self):
        self.assertFalse(sf.same_show("Doctor Who (1963)", "Doctor.Who.2005.S01"))
        self.assertFalse(sf.same_show("The Office (US)", "The Office (UK)"))
        self.assertEqual(sf.show_key("1923 (2022)"), ("1923", "2022"))   # a year as the whole title stays

    def test_season_names_have_no_title(self):
        self.assertEqual(sf.show_key("Season 2"), ("", None))
        self.assertEqual(sf.folder_for("S01", ["Show"]), "")
        self.assertTrue(sf.has_season_marker("Lioness.S02.1080p"))
        self.assertFalse(sf.has_season_marker("Lioness (2023)"))

    def test_new_folder_name(self):
        self.assertEqual(sf.new_folder_name("Jujutsu.Kaisen.S02.1080p.NF.WEB-DL"), "Jujutsu Kaisen")
        self.assertEqual(sf.new_folder_name("the.studio.2025.s01.1080p"), "The Studio (2025)")

    def test_find_folder_prefers_the_real_show_folder(self):
        tops = ["Fauda.S04.720p", "Fauda", "Fauda (2015)", "Shtisel"]
        self.assertEqual(sf.find_folder("Fauda.S05.1080p", tops), "Fauda (2015)")
        self.assertIsNone(sf.find_folder("Fauda.S05.1080p", ["Fauda.S04.720p"]))
        self.assertEqual(sf.find_folder("Lioness.S02", ["Special Ops - Lioness (2023)"],
                                        {"lioness": "Special Ops - Lioness (2023)"}), "Special Ops - Lioness (2023)")

    def test_groups_join_by_any_shared_id(self):
        items = sf.name_ids(["Jujutsu Kaisen (2020)", "Jujutsu.Kaisen.S02.1080p", "Shtisel",
                             "Special Ops - Lioness (2023)", "Lioness.S02.1080p"])
        items += [("Special Ops - Lioness (2023)", "tvdb:1"), ("Lioness.S02.1080p", "tvdb:1")]
        self.assertEqual(sf.groups(items), [["Jujutsu Kaisen (2020)", "Jujutsu.Kaisen.S02.1080p"],
                                            ["Lioness.S02.1080p", "Special Ops - Lioness (2023)"]])

    def test_titles_with_two_years_are_not_joined_by_name(self):
        self.assertEqual(sf.groups(sf.name_ids(["Doctor Who (1963)", "Doctor Who (2005)", "Doctor Who"])), [])

    def test_aliases_are_kept(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "a.json")
            sf.save_aliases({"lioness": "Special Ops - Lioness (2023)"}, p)
            sf.save_aliases({"fauda": "Fauda (2015)"}, p)
            self.assertEqual(sf.load_aliases(p), {"lioness": "Special Ops - Lioness (2023)", "fauda": "Fauda (2015)"})


class SplitPlan(unittest.TestCase):
    def test_sonarr_folder_is_main_and_each_extra_has_a_way(self):
        tops = ["Fauda (2015)", "Fauda.S05.1080p", "Fauda", "Jujutsu Kaisen", "Jujutsu.Kaisen.S02.1080p", "Shtisel"]
        torrents = [{"hash": "t1", "save_path": "/shows_downloads", "content_path": "/shows_downloads/Jujutsu Kaisen"},
                    {"hash": "t2", "save_path": "/shows_downloads",
                     "content_path": "/shows_downloads/Jujutsu.Kaisen.S02.1080p"}]
        copies = [{"hash": "c1", "path": f"{S}/Fauda.S05.1080p"}]
        plan = cl.split_plan(tops, [], {f"{S}/Fauda (2015)"}, torrents, copies)
        by = {e["main"]: e for e in plan}
        fauda = by["Fauda (2015)"]
        moves = {m["name"]: m for m in fauda["moves"]}
        self.assertEqual(moves["Fauda.S05.1080p"]["dst"], f"{S}/Fauda (2015)/Fauda.S05.1080p")
        self.assertEqual(moves["Fauda.S05.1080p"]["copies"], [["c1", f"{S}/Fauda.S05.1080p"]])
        self.assertEqual(moves["Fauda"]["dst"], f"{S}/Fauda (2015)")      # a show folder: its seasons go in
        jjk = by["Jujutsu Kaisen"]
        self.assertFalse(jjk["create"])
        m = jjk["moves"][0]
        self.assertEqual((m["do"], m["how"], m["hash"]), ("torrent", "setlocation", "t2"))

    def test_jellyfin_ids_join_names_that_differ(self):
        series = [{"name": "Lioness", "path": f"{S}/Special Ops - Lioness (2023)", "ids": ["tvdb:9"]},
                  {"name": "Lioness", "path": f"{S}/Lioness.S02.1080p", "ids": ["tvdb:9"]}]
        plan = cl.split_plan(["Special Ops - Lioness (2023)", "Lioness.S02.1080p"], series, set(), [], [])
        self.assertEqual(len(plan), 1)
        self.assertEqual(plan[0]["title"], "Lioness")
        self.assertEqual(plan[0]["main"], "Special Ops - Lioness (2023)")
        self.assertEqual(cl.jf_host("/media/shows/X"), f"{S}/X")

    def test_only_season_packs_get_a_new_folder(self):
        plan = cl.split_plan(["Lioness.S01.720p", "Lioness.S02.1080p"], None, set(), [], [])
        self.assertEqual((plan[0]["main"], plan[0]["create"]), ("Lioness", True))
        self.assertEqual(len(plan[0]["moves"]), 2)

    def test_left_alone_when_unsure(self):
        tops = ["Fauda (2015)", "Fauda (2015) copy"]   # not the same by name: nothing
        self.assertEqual(cl.split_plan(tops, [], set(), [], []), [])
        two = cl.split_plan(["Fauda", "Fauda (2015)"], [], {f"{S}/Fauda", f"{S}/Fauda (2015)"}, [], [])
        self.assertIn("Sonarr", two[0]["why"])
        self.assertEqual(cl.joinable(two), [])
        off = cl.split_plan(["Fauda", "Fauda.S02"], [], set(), None, [])   # Pi qBittorrent off
        self.assertEqual(off[0]["moves"][0]["do"], "skip")
        many = cl.split_plan(["Fauda", "Fauda.S02"], [], set(),
                             [{"hash": "a", "save_path": "/shows_downloads", "content_path": "/shows_downloads/Fauda.S02/a"},
                              {"hash": "b", "save_path": "/shows_downloads", "content_path": "/shows_downloads/Fauda.S02/b"}], [])
        self.assertEqual(many[0]["moves"][0]["do"], "skip")

    def test_library_pass_lists_splits_from_the_scan(self):
        data = {"videos": [], "junk": [], "parts": [], "empty": [], "tops": {S: ["Fauda (2015)", "Fauda.S05"]}}
        res = cl.library_pass(data=data, torrents=[], tracked=lambda p: None, arr_dirs=set(), copies=None, series=None)
        self.assertEqual(res["splits"][0]["main"], "Fauda (2015)")
        self.assertIn("in more than one folder", cl.library_text(res))
        self.assertIsNotNone(cl._ask("join", {"lib": res}))


class Merge(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.join(self.tmp.name, "shows")
        os.makedirs(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def put(self, rel, data=b"x"):
        p = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as fh:
            fh.write(data)

    def test_merge_moves_and_never_overwrites(self):
        self.put("Fauda (2015)/Season 01/Fauda - S01E01.mkv", b"keep")
        self.put("Fauda/Season 01/Fauda - S01E01.mkv", b"other")
        self.put("Fauda/Season 02/Fauda - S02E01.mkv")
        self.put("Fauda.S05.1080p/Fauda.S05E01.mkv")
        r = self.root
        res = run_script(cl.MERGE_PY, {"roots": [r], "pairs": [[f"{r}/Fauda", f"{r}/Fauda (2015)"],
                                                                [f"{r}/Fauda.S05.1080p", f"{r}/Fauda (2015)/Fauda.S05.1080p"],
                                                                [f"{r}/.hidden", f"{r}/x"]]})
        self.assertEqual(len(res["done"]), 2)
        self.assertEqual(len(res["failed"]), 1)
        with open(f"{r}/Fauda (2015)/Season 01/Fauda - S01E01.mkv", "rb") as fh:
            self.assertEqual(fh.read(), b"keep")
        self.assertTrue(os.path.isfile(f"{r}/Fauda/Season 01/Fauda - S01E01.mkv"))   # same name: left
        self.assertEqual([k[0] for k in res["kept"]], [f"{r}/Fauda/Season 01/Fauda - S01E01.mkv"])
        self.assertTrue(os.path.isfile(f"{r}/Fauda (2015)/Season 02/Fauda - S02E01.mkv"))
        self.assertTrue(os.path.isfile(f"{r}/Fauda (2015)/Fauda.S05.1080p/Fauda.S05E01.mkv"))
        self.assertFalse(os.path.exists(f"{r}/Fauda.S05.1080p"))

    def test_join_split_moves_on_the_drive_and_remembers(self):
        self.put("Fauda (2015)/Season 01/a.mkv")
        self.put("Fauda.S05.1080p/b.mkv")
        r = self.root
        plan = cl.split_plan(["Fauda (2015)", "Fauda.S05.1080p"], [], set(), [], [], root=r)
        local = lambda script, args: run_script(script, args)   # noqa: E731
        with tempfile.NamedTemporaryFile(suffix=".json") as al, \
                patch.object(cl, "_media", local), patch.object(sf, "ALIASES_FILE", al.name), \
                patch("brokenfiles.rescan") as rescan:
            res = cl.join_split(plan, root=r)
            self.assertEqual(res["failed"], [])
            self.assertEqual(sf.load_aliases(al.name)["fauda"], "Fauda (2015)")
        self.assertTrue(os.path.isfile(f"{r}/Fauda (2015)/Fauda.S05.1080p/b.mkv"))
        rescan.assert_called_once()

    def test_join_split_through_qbittorrent(self):
        r = self.root
        plan = cl.split_plan(["Jujutsu Kaisen (2020)", "Jujutsu Kaisen", "Jujutsu.Kaisen.S03"], [], set(),
                             [{"hash": "t1", "save_path": "/shows_downloads", "content_path": "/shows_downloads/Jujutsu Kaisen"},
                              {"hash": "t2", "save_path": "/shows_downloads",
                               "content_path": "/shows_downloads/Jujutsu.Kaisen.S03"}], [])

        class QB:
            calls = []

            def files(self, h):
                return [{"name": "Jujutsu Kaisen/Season 02/e1.mkv"}] if h == "t1" else [{"name": "Jujutsu.Kaisen.S03/e.mkv"}]

            def _call(self, path, form):
                QB.calls.append((path, form))
        with patch("torrent2._get_qbit", lambda: QB()), \
                patch.object(cl, "_media", lambda script, args: {"there": []}), \
                patch.object(sf, "save_aliases"), patch("brokenfiles.rescan"):
            res = cl.join_split(plan, root=S)
        self.assertEqual(len(res["done"]), 2, res)
        self.assertIn(("/api/v2/torrents/renameFolder",
                       {"hash": "t1", "oldPath": "Jujutsu Kaisen", "newPath": "Jujutsu Kaisen (2020)"}), QB.calls)
        self.assertIn(("/api/v2/torrents/setLocation",
                       {"hashes": "t2", "location": "/shows_downloads/Jujutsu Kaisen (2020)"}), QB.calls)

    def test_a_clash_in_qbittorrent_is_left(self):
        plan = cl.split_plan(["Fauda (2015)", "Fauda"], [], set(),
                             [{"hash": "t1", "save_path": "/shows_downloads", "content_path": "/shows_downloads/Fauda"}], [])

        class QB:
            def files(self, h):
                return [{"name": "Fauda/Season 01/e1.mkv"}]

            def _call(self, path, form):
                raise AssertionError("must not move")
        with patch("torrent2._get_qbit", lambda: QB()), \
                patch.object(cl, "_media", lambda script, args: {"there": args["paths"]}), patch("brokenfiles.rescan"):
            res = cl.join_split(plan, root=S)
        self.assertEqual(res["done"], [])
        self.assertIn("both folders", res["failed"][0][1])


class RenamerFolder(unittest.TestCase):
    def test_new_season_goes_into_the_existing_folder(self):
        import renamer
        t = {"save_path": "/shows_downloads"}
        self.assertEqual(renamer.existing_show_folder(t, "Jujutsu Kaisen", "Jujutsu.Kaisen.S03",
                                                      folders=["Jujutsu Kaisen (2020)", "Shtisel"]), "Jujutsu Kaisen (2020)")
        self.assertEqual(renamer.existing_show_folder(t, "New Show", folders=["Jujutsu Kaisen (2020)"]), "New Show")
        self.assertEqual(renamer.existing_show_folder({"save_path": "/downloads"}, "Jujutsu Kaisen",
                                                      folders=["Jujutsu Kaisen (2020)"]), "Jujutsu Kaisen")


class SeasonNumber(unittest.TestCase):
    """One whole season in a release name, so the offsite box sync can name its folder "Season N"."""

    def test_one_season(self):
        for name, want in (("Lioness.2023.S03.2160p.ATV.WEB-DL", 3), ("Fauda.S05.1080p.WEB-DL", 5),
                           ("Jujutsu Kaisen - Season 01 [2020-2021] COMPLETE 1080p Hybrid ITA BDRip x265 [SEV]", 1),
                           ("Jujutsu Kaisen - S3 - 2160p HDR Ai Upscale -Mesc", 3),
                           ("The Boys (2019) Season 2 S02", 2)):
            self.assertEqual(sf.season_number(name), want, name)

    def test_not_one_season(self):
        for name in ("Show.S02E05.1080p", "Show.2x05.720p", "Show.S01-S03.1080p", "Show Seasons 1-3",
                     "Show Season 1 & 2", "Show.S01.S02.720p", "Gossip Girl 2007 Complete Seasons 1 to 6 DVDRip",
                     "Naruto Complete Series + Movies Uncut", "Some.Movie.2019.1080p", "Topaz_Video_Pro_1.7.2", ""):
            self.assertIsNone(sf.season_number(name), name)

    def test_season_dir(self):
        self.assertEqual(sf.season_dir(["Season 1", "season.02", "Extras"], 2), "season.02")
        self.assertEqual(sf.season_dir(["Season 01"], 1), "Season 01")
        self.assertIsNone(sf.season_dir(["Season 10", "Season 1 extras"], 1))


class YearsKeepShowsApart(unittest.TestCase):
    """Two shows with one title ("Ghosts" 2019 and 2021): a join or a name without a year must not
    put one show's season in the other's folder."""
    def test_a_remembered_join_does_not_take_a_show_of_another_year(self):
        aliases = {"ghosts": "Ghosts (2019)"}
        self.assertEqual(sf.find_folder("Ghosts.2021.S04.1080p.WEB-DL", ["Ghosts (2019)", "Ghosts (2021)"], aliases),
                         "Ghosts (2021)")
        self.assertEqual(sf.folder_for("Ghosts.2021.S04.1080p.WEB-DL", ["Ghosts (2019)"], aliases), "Ghosts (2021)")
        self.assertEqual(sf.find_folder("Ghosts.S04.1080p", ["Ghosts (2019)", "Ghosts (2021)"], aliases),
                         "Ghosts (2019)")                      # no year: the join still counts

    def test_the_renamer_checks_the_release_year_too(self):
        import renamer
        with patch.object(sf, "load_aliases", lambda path=None: {}):
            got = renamer.existing_show_folder({"save_path": "/shows_downloads"}, "Ghosts",
                                               "Ghosts.2021.S04.1080p.WEB-DL", folders=["Ghosts (2019)"])
            same = renamer.existing_show_folder({"save_path": "/shows_downloads"}, "Ghosts",
                                                "Ghosts.2019.S04.1080p.WEB-DL", folders=["Ghosts (2019)"])
        self.assertNotEqual(got, "Ghosts (2019)")
        self.assertEqual(same, "Ghosts (2019)")


if __name__ == "__main__":
    unittest.main()
