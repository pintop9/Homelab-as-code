"""New Sonarr/Radarr imports lose their site tags on their own, and /clean lists recent clean-ups (cleanup.py)."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import cleanup as cl
import ready_watch as rw

M, S = "/storage/movies", "/storage/shows"
ARR = f"{M}/Dune (2021)"
VIDEO = f"{ARR}/www.UIndex.org - Dune.2021.1080p.mkv"
SUB = f"{ARR}/www.UIndex.org - Dune.2021.1080p.en.srt"


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for p in (patch.object(cl, "LOG_FILE", os.path.join(self.tmp.name, "clean_state.json")),
                  patch.dict(os.environ, {"CLEAN_ON_IMPORT": "on"}),
                  patch("brokenfiles.host_path", side_effect=lambda p: p)):
            p.start()
            self.addCleanup(p.stop)
        self.renamed = []

    def fake_rename(self, plan):
        todo = [i for i in plan if i["do"] != "skip"]
        self.renamed += todo
        return {"done": [[i["path"], os.path.join(os.path.dirname(i["path"]), i["new"])] for i in todo],
                "failed": []}

    def fix(self, items, listing=None, arr_dirs=None, torrents=()):
        return cl.fix_imports(items, torrents=list(torrents), arr_dirs={ARR} if arr_dirs is None else arr_dirs,
                              listing=listing if listing is not None else {ARR: []}, rename=self.fake_rename)


class FixImports(Base):
    def test_tagged_import_is_renamed_with_its_subtitle_and_followed_by_its_new_name(self):
        items = [{"path": VIDEO, "title": "Dune (2021)", "key": ARR}]
        out = self.fix(items, listing={ARR: [os.path.basename(VIDEO), os.path.basename(SUB), "poster.jpg"]})
        self.assertEqual(out[0]["path"], f"{ARR}/Dune.2021.1080p.mkv")
        self.assertEqual(out[0]["title"], "Dune (2021)")
        self.assertEqual(sorted(i["new"] for i in self.renamed), ["Dune.2021.1080p.en.srt", "Dune.2021.1080p.mkv"])
        self.assertTrue(all(i["do"] == "arr" and i["arr_dir"] == ARR for i in self.renamed))   # Radarr rescans
        log = cl.load_log()
        self.assertEqual({(e["do"], e["new"], e["how"]) for e in log},
                         {("renamed", "Dune.2021.1080p.mkv", "import"), ("renamed", "Dune.2021.1080p.en.srt", "import")})

    def test_clean_names_are_left_alone(self):
        items = [{"path": f"{ARR}/Dune.2021.1080p.mkv"}]
        self.assertEqual(self.fix(items), items)
        self.assertEqual(self.renamed, [])
        self.assertEqual(cl.load_log(), [])

    def test_off_switch(self):
        with patch.dict(os.environ, {"CLEAN_ON_IMPORT": "off"}):
            self.assertEqual(self.fix([{"path": VIDEO}])[0]["path"], VIDEO)
        self.assertEqual(self.renamed, [])

    def test_sonarr_radarr_unreachable_leaves_it_and_says_so(self):
        out = cl.fix_imports([{"path": VIDEO}], torrents=[], arr_dirs=None, listing={}, rename=self.fake_rename)
        self.assertEqual(out[0]["path"], VIDEO)
        self.assertEqual(self.renamed, [])
        self.assertEqual(cl.load_log()[0]["do"], "left")

    def test_outside_a_sonarr_radarr_folder_is_not_renamed(self):
        out = self.fix([{"path": f"{M}/Loose/www.uindex.com - Film.2020.mkv"}])
        self.assertEqual(out[0]["path"], f"{M}/Loose/www.uindex.com - Film.2020.mkv")
        self.assertEqual(self.renamed, [])
        self.assertEqual(cl.load_log()[0]["why"], "not in a Sonarr/Radarr folder")

    def test_outside_the_library_roots_is_ignored(self):
        self.assertEqual(self.fix([{"path": "/elsewhere/www.uindex.com - X.mkv"}])[0]["path"],
                         "/elsewhere/www.uindex.com - X.mkv")
        self.assertEqual(cl.load_log(), [])


class Siblings(unittest.TestCase):
    def test_only_files_starting_with_the_video_name(self):
        listing = {ARR: [os.path.basename(VIDEO), os.path.basename(SUB), "www.UIndex.org - Other.srt", "poster.jpg"]}
        self.assertEqual(cl.siblings_of([VIDEO], listing), [SUB])


class ListScript(unittest.TestCase):
    def test_lists_plain_files_inside_the_roots_only(self):
        with tempfile.TemporaryDirectory() as root:
            d = os.path.join(root, "Film")
            os.makedirs(os.path.join(d, "sub"))
            for n in ("a.mkv", "a.en.srt", ".hidden"):
                open(os.path.join(d, n), "w").close()
            args = {"roots": [root], "dirs": [d, "/etc"]}
            p = subprocess.run([sys.executable, "-", json.dumps(args)], input=cl.LIST_PY,
                               capture_output=True, text=True)
            self.assertEqual(json.loads(p.stdout), {d: ["a.en.srt", "a.mkv"]})


class ReadyHook(unittest.TestCase):
    def setUp(self):
        rw.reset_for_tests()
        self.addCleanup(rw.reset_for_tests)
        hooks = patch.object(rw, "import_hooks", [])
        hooks.start()
        self.addCleanup(hooks.stop)

    def records(self, rid):
        return {"records": [{"id": rid, "eventType": "downloadFolderImported",
                             "data": {"importedPath": "/movies/Dune (2021)/www.UIndex.org - Dune.2021.mkv"},
                             "movie": {"title": "Dune", "year": 2021}}]}

    def poll(self, rid):
        import arr_watchlist
        with patch.object(arr_watchlist, "api_key", side_effect=lambda a: "k" if a == "radarr" else ""), \
                patch.object(arr_watchlist, "call", return_value=self.records(rid)), \
                patch.object(rw, "_unmap", side_effect=lambda app, p: "/storage" + p), \
                patch.object(rw, "_gone", return_value=False), \
                patch.object(rw, "_save"):       # _gone: this machine may really have that folder
            return rw.poll_arr(force=True)

    def test_new_import_is_followed_under_the_name_the_hook_gave_it(self):
        self.poll(1)                     # first read: starts from now
        rw.import_hooks.append(lambda items: [dict(i, path=i["path"].replace("www.UIndex.org - ", "")) for i in items])
        self.assertEqual(self.poll(2), 1)
        self.assertTrue(rw.is_claimed(f"{M}/Dune (2021)/Dune.2021.mkv"))

    def test_a_failing_hook_changes_nothing(self):
        self.poll(1)
        rw.import_hooks.append(lambda items: 1 / 0)
        self.assertEqual(self.poll(2), 1)
        self.assertTrue(rw.is_claimed(f"{M}/Dune (2021)/www.UIndex.org - Dune.2021.mkv"))


class Recent(Base):
    def test_log_keeps_the_newest_and_the_text_shows_them_newest_first(self):
        with patch.object(cl, "LOG_KEEP", 3):
            for n in range(5):
                cl.record([{"do": "deleted", "name": f"f{n}.mkv", "how": "tap"}], now=1000 + n)
        log = cl.load_log()
        self.assertEqual([e["name"] for e in log], ["f2.mkv", "f3.mkv", "f4.mkv"])
        text = cl.recent_text(log, now=1000 + 7200)
        self.assertLess(text.index("f4.mkv"), text.index("f2.mkv"))
        self.assertIn("1 h ago", text)

    def test_entries_from_results(self):
        e = cl._entries("tap", {"deleted": ["h1"], "failed": [["/x/y.mkv", "busy"]]}, names={"h1": "Public.Torrent"})
        self.assertEqual([(x["do"], x["name"]) for x in e], [("deleted", "Public.Torrent"), ("left", "y.mkv")])
        r = cl._entries("import", {"done": [["/a/www.uindex.com - b.mkv", "/a/b.mkv"]]}, renamed=True)
        self.assertEqual((r[0]["name"], r[0]["new"]), ("www.uindex.com - b.mkv", "b.mkv"))

    def test_empty_log_and_rename_lines(self):
        self.assertIn("None yet", cl.recent_text([]))
        text = cl.recent_text([{"do": "renamed", "name": "www.uindex.com - <b>.mkv", "new": "b.mkv",
                                "how": "import", "t": 0}], now=120)
        self.assertIn("on import", text)
        self.assertIn("&lt;b&gt;", text)            # names are escaped

    def test_home_shows_the_recent_list(self):
        cl.record([{"do": "renamed", "name": "www.uindex.com - b.mkv", "new": "b.mkv", "how": "import"}])
        with patch("brokenfiles.load_state", return_value={"files": {}}):
            self.assertIn("b.mkv", cl.home_text())


if __name__ == "__main__":
    unittest.main()
