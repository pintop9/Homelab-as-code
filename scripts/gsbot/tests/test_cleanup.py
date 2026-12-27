"""🧹 /clean (cleanup.py): duplicates, junk, public seedbox torrents, PrivTracker list."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import cleanup as cl

MB = 1024 * 1024
S, M = "/storage/shows", "/storage/movies"


class Keys(unittest.TestCase):
    def test_release_and_sonarr_names_are_the_same_episode(self):
        a = cl.episode_key(f"{S}/Ted.Lasso.S01.1080p/Ted.Lasso.S01E03.1080p.WEB.mkv")
        b = cl.episode_key(f"{S}/Ted Lasso (2020)/Season 01/Ted Lasso (2020) - S01E03 - Trent Crimm.mkv")
        self.assertEqual(a[:3], b[:3])
        self.assertEqual(a[:3], ("ted lasso", 1, (3,)))

    def test_multi_episode_and_1x02(self):
        self.assertEqual(cl.episode_key(f"{S}/Show/Show.S02E01E02.mkv")[2], (1, 2))
        self.assertEqual(cl.episode_key(f"{S}/Show/Show - S02E01-E02 - Two.mkv")[2], (1, 2))
        self.assertEqual(cl.episode_key(f"{S}/Show/Show 1x05.mkv")[1:3], (1, (5,)))
        self.assertIsNone(cl.episode_key(f"{S}/Show/Show 1920x1080 trailer.mkv"))

    def test_show_name_from_folder_when_file_has_none(self):
        self.assertEqual(cl.episode_key(f"{S}/The.Bear.S02.720p/S02E04.mkv")[0], "the bear")

    def test_movie_keys(self):
        a = cl.movie_key(f"{M}/Dune Part Two (2024)/Dune Part Two (2024).mkv")
        b = cl.movie_key(f"{M}/Dune.Part.Two.2024.2160p.WEB-DL/Dune.Part.Two.2024.2160p.WEB-DL.mkv")
        self.assertEqual(a, b)
        self.assertEqual(cl.movie_key(f"{M}/Old Film (1999)/old-cd2.avi"), ("old film", "1999", "2"))
        self.assertIsNone(cl.movie_key(f"{M}/home video/clip.mkv"))

    def test_uindex_tag_does_not_hide_a_duplicate(self):
        a = cl.movie_key(f"{M}/www.UIndex.com - Dune 2021 1080p/www.UIndex.com - Dune 2021 1080p.mkv")
        self.assertEqual(a, cl.movie_key(f"{M}/Dune (2021)/Dune (2021).mkv"))
        e = cl.episode_key(f"{S}/www.uindex.com_The.Bear.S02/www.uindex.com_The.Bear.S02E04.mkv")
        self.assertEqual(e[:3], ("the bear", 2, (4,)))


def v(path, size=1000 * MB, mtime=1.0, nlink=1):
    return [path, size, mtime, nlink]


class Duplicates(unittest.TestCase):
    def test_groups_and_keeper(self):
        sonarr = f"{S}/Ted Lasso (2020)/Season 01/Ted Lasso (2020) - S01E03 - Trent Crimm.mkv"
        loose = f"{S}/Ted.Lasso.S01.1080p/Ted.Lasso.S01E03.1080p.mkv"
        groups = cl.find_duplicates([v(sonarr, 800 * MB), v(loose, 2000 * MB), v(f"{S}/Other/Other.S01E03.mkv")])
        self.assertEqual(len(groups), 1)
        keep, extras = cl.plan_group(groups[0], lambda p: {"app": "sonarr", "file_id": 7} if p == sonarr else None)
        self.assertEqual(keep["path"], loose)             # the bigger copy stays, also over Sonarr's
        self.assertEqual([e["path"] for e in extras], [sonarr])
        same = cl.find_duplicates([v(sonarr, 800 * MB), v(loose, 800 * MB)])[0]
        keep, _ = cl.plan_group(same, lambda p: {"app": "sonarr", "file_id": 7} if p == sonarr else None)
        self.assertEqual(keep["path"], sonarr)            # same size: Sonarr's copy stays
        keep, _ = cl.plan_group(cl.find_duplicates([v(sonarr, 800 * MB), v(loose, 2000 * MB)])[0], lambda p: None)
        self.assertEqual(keep["path"], loose)             # nothing tracked: the biggest stays

    def _lib(self, n=1, tracked=lambda p: None, torrents=()):
        vids = []
        for i in range(1, n + 1):
            vids += [v(f"{S}/Show/Season 01/Show - S01E{i:02d}.mkv", 800 * MB),
                     v(f"{S}/Show.S01.1080p/Show.S01E{i:02d}.1080p.mkv", 2000 * MB)]
        data = {"videos": vids, "junk": [], "parts": [], "empty": []}
        with patch("brokenfiles.host_path", side_effect=lambda p: p):
            return cl.library_pass(data=data, torrents=list(torrents), tracked=tracked, arr_dirs=set())

    def test_bigger_copy_stays_and_sonarrs_smaller_one_goes_through_sonarr(self):
        lib = self._lib(tracked=lambda p: {"app": "sonarr", "file_id": 3} if "/Season 01/" in p else None)
        g = lib["dups"][0]
        self.assertIn("1080p", g["keep"]["path"])
        self.assertEqual([f["do"] for f in g["extras"]], ["arr"])
        text, _kb = cl.dup_confirm(lib)
        self.assertIn("take the kept copy", text)          # says what Sonarr/Radarr do after

    def test_switch_keeps_the_other_copy_and_back(self):
        lib = self._lib()
        g = lib["dups"][0]
        big, small = g["keep"]["path"], g["extras"][0]["path"]
        self.assertTrue(cl.switch_keeper(g))
        self.assertEqual((g["keep"]["path"], [f["path"] for f in g["extras"]]), (small, [big]))
        self.assertEqual(g["extras"][0]["do"], "file")      # the old keeper now has a plan too
        self.assertEqual(cl.deletable_dups(lib["dups"])[0]["path"], big)
        cl.switch_keeper(g)
        self.assertEqual(g["keep"]["path"], big)

    def test_switch_goes_round_three_copies(self):
        vids = [v(f"{M}/A (2010)/A (2010).mkv", 900 * MB), v(f"{M}/A.2010.720p/A.2010.720p.mkv", 700 * MB),
                v(f"{M}/A.2010.2160p/A.2010.2160p.mkv", 5000 * MB)]
        lib = cl.library_pass(data={"videos": vids, "junk": [], "parts": [], "empty": []}, torrents=[],
                              tracked=lambda p: None, arr_dirs=set())
        g = lib["dups"][0]
        seen = []
        for _ in range(3):
            seen.append(g["keep"]["path"])
            self.assertEqual(len(g["extras"]), 2)
            cl.switch_keeper(g)
        self.assertEqual(len(set(seen)), 3)
        self.assertIn("2160p", seen[0])
        self.assertEqual(g["keep"]["path"], seen[0])

    def test_switch_needs_a_plan_for_the_old_keeper(self):
        g = {"keep": {"path": "a", "size": 2}, "extras": [{"path": "b", "size": 1, "do": "file"}]}
        self.assertFalse(cl.switch_keeper(g))
        self.assertEqual(g["keep"]["path"], "a")

    def test_question_lists_pairs_with_a_switch_button_each(self):
        lib = self._lib(n=8)
        text, kb = cl.dup_confirm(lib)
        data = [b.callback_data for row in kb.inline_keyboard for b in row]
        self.assertIn("Delete these 8 extra copies? (6.2 GB)", text)
        self.assertIn("Page 1 of 2", text)
        self.assertEqual([d for d in data if d.startswith("cln:sw:")], [f"cln:sw:{i}:0" for i in range(6)])
        self.assertIn("cln:pg:1", data)
        self.assertNotIn("cln:pg:-1", data)
        self.assertEqual(data[-2:], ["cln:yes:dup", "cln:x"])
        text2, kb2 = cl.dup_confirm(lib, 1)
        data2 = [b.callback_data for row in kb2.inline_keyboard for b in row]
        self.assertIn("<b>7.</b>", text2)
        self.assertEqual([d for d in data2 if d.startswith("cln:sw:")], ["cln:sw:6:1", "cln:sw:7:1"])
        self.assertIn("cln:pg:0", data2)
        self.assertEqual(cl.dup_confirm(lib, 99)[0], text2)        # past the end: the last page

    def test_question_follows_a_switch(self):
        lib = self._lib(n=2)
        cl.switch_keeper(lib["dups"][0])
        text, _kb = cl.dup_confirm(lib)
        self.assertIn("(2.7 GB)", text)                       # 2000 MB + 800 MB now
        self.assertIn("<b>1.</b> keep <b>Show - S01E01.mkv</b>", text)

    def test_no_yes_button_when_only_torrent_copies_are_left(self):
        torrents = [{"save_path": S, "content_path": f"{S}/Show.S01.1080p"}]
        lib = self._lib(torrents=torrents)                     # the big copy is in a torrent
        g = lib["dups"][0]
        self.assertEqual(g["extras"][0]["do"], "file")         # default: the small loose copy goes
        cl.switch_keeper(g)                                    # keep the small one: the extra is the torrent's
        text, kb = cl.dup_confirm(lib)
        data = [b.callback_data for row in kb.inline_keyboard for b in row]
        self.assertIn("Nothing would be deleted", text)
        self.assertNotIn("cln:yes:dup", data)
        self.assertIsNone(cl._ask("dup", {"lib": lib}))

    def test_taps_switch_and_turn_the_page(self):
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        lib = self._lib(n=8)
        big = lib["dups"][6]["keep"]["path"]

        def tap(data):
            q = SimpleNamespace(data=data, answer=AsyncMock(), edit_message_text=AsyncMock(),
                                message=SimpleNamespace(reply_text=AsyncMock()))
            ctx = SimpleNamespace(chat_data={"cln": {"lib": lib}})
            with patch.object(cl, "_owner", return_value=True):
                asyncio.run(cl.on_callback(SimpleNamespace(callback_query=q), ctx))
            return q
        q = tap("cln:pg:1")
        self.assertIn("Page 2 of 2", q.edit_message_text.call_args.args[0])
        q = tap("cln:sw:6:1")
        self.assertNotEqual(lib["dups"][6]["keep"]["path"], big)
        self.assertIn("Page 2 of 2", q.edit_message_text.call_args.args[0])      # stays on its page
        q = tap("cln:sw:99:0")                                   # a stale button: nothing switched, no crash
        q.message.reply_text.assert_not_called()
        lib["dups"] = []
        q = tap("cln:pg:0")
        self.assertIn("/clean", q.edit_message_text.call_args.args[0])

    def test_two_tracked_copies_are_left_alone(self):
        data = {"videos": [v(f"{S}/Doctor Who/Season 01/Doctor Who - S01E01.mkv"),
                           v(f"{S}/Doctor Who (2005)/Season 01/Doctor Who - S01E01.mkv")],
                "junk": [], "parts": [], "empty": []}
        res = cl.library_pass(data=data, torrents=[], tracked=lambda p: {"app": "sonarr", "file_id": 1}, arr_dirs=set())
        self.assertEqual(res["dups"], [])

    def test_fit_cuts_at_a_line(self):
        text = cl.fit("\n".join(f"<b>{i}</b>" for i in range(2000)))
        self.assertLessEqual(len(text), 3902)
        self.assertTrue(text.endswith("</b>\n…"))

    def test_not_duplicates(self):
        self.assertEqual(cl.find_duplicates([
            v(f"{S}/Doctor Who (2005)/Season 01/Doctor Who (2005) - S01E01.mkv"),
            v(f"{S}/Doctor Who (1963)/Season 01/Doctor Who (1963) - S01E01.mkv"),     # other years
            v(f"{M}/Film (2001)/Film (2001) - cd1.mkv"), v(f"{M}/Film (2001)/Film (2001) - cd2.mkv"),
            v(f"{M}/Film (2001)/Featurettes/Film (2001) making of.mkv"),
            v("/elsewhere/Film (2001).mkv")]), [])

    def test_extra_action(self):
        self.assertEqual(cl.extra_action({"path": "a", "nlink": 2}, lambda p: False), "link")
        self.assertEqual(cl.extra_action({"path": "a", "nlink": 1}, lambda p: True), "torrent")
        self.assertEqual(cl.extra_action({"path": "a", "nlink": 1, "arr": {"app": "radarr"}}, lambda p: False), "arr")
        self.assertEqual(cl.extra_action({"path": "a", "nlink": 1, "arr": None}, lambda p: False), "file")


class LibraryPass(unittest.TestCase):
    def test_parts_dirs_and_text(self):
        data = {"videos": [v(f"{M}/A (2010)/A (2010).mkv", 900 * MB), v(f"{M}/A.2010.1080p/A.2010.1080p.mkv", 700 * MB)],
                "junk": [[f"{M}/A.2010.1080p/RARBG.exe", 10, "junk"]],
                "parts": [[f"{S}/X/X.S01E01.mkv.!qB", 5], [f"{S}/Y/Y.S01E01.mkv.!qB", 5]],
                "empty": [f"{S}/Gone", f"{S}/Kept (2020)", f"{S}/Kept (2020)/Season 02"]}
        torrents = [{"save_path": f"{S}/Y", "content_path": f"{S}/Y"}]
        with patch("brokenfiles.host_path", side_effect=lambda p: p):
            res = cl.library_pass(data=data, torrents=torrents, tracked=lambda p: None,
                                  arr_dirs={f"{S}/Kept (2020)"})
        self.assertEqual(len(res["dups"]), 1)
        self.assertEqual(res["dups"][0]["extras"][0]["do"], "file")
        self.assertEqual([j[0] for j in res["junk"]], [f"{M}/A.2010.1080p/RARBG.exe", f"{S}/X/X.S01E01.mkv.!qB"])
        self.assertEqual(res["dirs"], [f"{S}/Gone", f"{S}/Kept (2020)/Season 02"])
        text = cl.library_text(res)
        self.assertIn("1 duplicate", text)
        self.assertIn("RARBG.exe", text)

    def test_one_file_listed_twice_is_not_a_duplicate(self):
        f = v(f"{S}/Fauda/Season 05/Fauda.S05E10.2160p.WEB-DL.H.265-HBRW.mkv", 3000 * MB)
        self.assertEqual(cl.find_duplicates([f, list(f)]), [])

    def test_same_name_copies_show_their_folders_and_torrent_space(self):
        name = "Fauda.S05E10.2160p.WEB-DL.H.265-HBRW.mkv"
        data = {"videos": [v(f"{S}/Fauda/Season 05/{name}", 3000 * MB),
                           v(f"{S}/Fauda.S05.2160p.WEB-DL.H.265-HBRW/{name}", 3000 * MB)],
                "junk": [], "parts": [], "empty": []}
        torrents = [{"save_path": S, "content_path": f"{S}/Fauda.S05.2160p.WEB-DL.H.265-HBRW"}]
        tracked = lambda p: {"app": "sonarr"} if "/Season 05/" in p else None   # noqa: E731
        with patch("brokenfiles.host_path", side_effect=lambda p: p):
            res = cl.library_pass(data=data, torrents=torrents, tracked=tracked, arr_dirs=set())
        self.assertEqual(res["dups"][0]["extras"][0]["do"], "torrent")
        text = cl.library_text(res)
        self.assertIn("📁 Season 05", text)
        self.assertIn("📁 Fauda.S05.2160p.WEB-DL.H.265-HBRW", text)
        self.assertIn("0 B to free, 2.9 GB more held by qBittorrent torrents", text)
        self.assertIn("Removing a torrent with its files", text)

    def test_different_names_show_no_folder(self):
        res = {"dups": [{"keep": {"path": f"{M}/A (2010)/A (2010).mkv", "size": 900 * MB},
                         "extras": [{"path": f"{M}/A.2010/A.2010.mkv", "size": 700 * MB, "do": "file"}]}],
               "junk": [], "dirs": [], "seen": 2}
        text = cl.library_text(res)
        self.assertNotIn("📁", text)
        self.assertNotIn("held by qBittorrent", text)

    def test_no_torrent_list_keeps_parts_and_unknown_arr_keeps_top_folders(self):
        data = {"videos": [], "junk": [], "parts": [[f"{S}/X/X.mkv.!qB", 5]], "empty": [f"{S}/Top", f"{S}/Top/Sub"]}
        res = cl.library_pass(data=data, torrents=None, tracked=lambda p: None, arr_dirs=None)
        self.assertEqual(res["junk"], [])
        self.assertEqual(res["dirs"], [f"{S}/Top/Sub"])


def run_script(script, args):
    p = subprocess.run([sys.executable, "-", json.dumps(args)], input=script, capture_output=True, text=True)
    return json.loads(p.stdout.strip().splitlines()[-1])


class Scripts(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.join(self.tmp.name, "shows")
        self.addCleanup(self.tmp.cleanup)

    def make(self, rel, size):
        p = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.truncate(size)
        return p

    def test_scan_sorts_files(self):
        big = self.make("S/S.S01E01.mkv", 60 * MB)
        sample = self.make("S/Sample/s.mkv", 5 * MB)
        exe = self.make("S/setup.exe", 10)
        self.make(".seedbox-incoming/S.S01E02.mkv", 60 * MB)
        os.makedirs(os.path.join(self.root, "Empty"))
        out = run_script(cl.SCAN_PY, {"roots": [self.root], "video": list(cl.VIDEO_EXTS), "junk": list(cl.JUNK_EXTS),
                                      "min": cl.MIN_VIDEO, "sample_max": cl.SAMPLE_MAX, "part_age": 0})
        self.assertEqual([x[0] for x in out["videos"]], [big])
        self.assertEqual(sorted(x[0] for x in out["junk"]), sorted([sample, exe]))
        self.assertEqual(out["empty"], [os.path.join(self.root, "Empty")])

    def test_scan_lists_a_file_once_when_roots_overlap(self):
        big = self.make("S/S.S01E01.mkv", 60 * MB)
        out = run_script(cl.SCAN_PY, {"roots": [self.root, os.path.join(self.root, "S"), self.root + "/"],
                                      "video": list(cl.VIDEO_EXTS), "junk": list(cl.JUNK_EXTS),
                                      "min": cl.MIN_VIDEO, "sample_max": cl.SAMPLE_MAX, "part_age": 0})
        self.assertEqual([x[0] for x in out["videos"]], [big])

    def test_delete_only_listed_unchanged_files_inside_roots(self):
        a = self.make("Show.S01/a.mkv", 100)
        b = self.make("Kept/b.mkv", 100)
        c = self.make("Kept/c.mkv", 100)
        outside = os.path.join(self.tmp.name, "outside.mkv")
        open(outside, "wb").close()
        res = run_script(cl.DELETE_PY, {"roots": [self.root], "files": [[a, 100], [b, 100], [c, 999], [outside, 0],
                                                                        [self.root + "/x/../Kept/c.mkv", 100]],
                                        "dirs": [], "keep": [os.path.join(self.root, "Kept")], "keep_top": False})
        self.assertEqual(sorted(res["deleted"]), sorted([a, b]))
        self.assertFalse(os.path.exists(os.path.dirname(a)))     # left empty: gone
        self.assertTrue(os.path.isdir(os.path.dirname(b)))       # a Sonarr folder: stays
        self.assertTrue(os.path.exists(c) and os.path.exists(outside))
        self.assertEqual(len(res["failed"]), 3)


class FakeSync:
    """The bits of seedbox_sync that /clean uses."""
    def __init__(self, torrents, synced=None):
        self.t, self.synced, self.deleted, self.logged = torrents, synced or {}, [], []

    def kind(self, t):
        return "pt" if "privtracker" in (t.get("tracker") or "") else ""

    def surely_public(self, qb, t):
        return not t.get("private") and bool(t.get("tracker"))

    def load_state(self):
        return {"synced": self.synced}

    def local_size(self, path):
        return 100

    def arr_imported(self, cfg, app, h):
        return h == "arr1"

    def deletion_log(self, line):
        self.logged.append(line)

    def torrents(self):
        return self.t

    def delete(self, h):
        self.deleted.append(h)


class Cfg:
    arr = {"tv-sonarr": "sonarr"}
    seed_only = {"pt-hunt", "seed"}


class Seedbox(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile()
        self.addCleanup(self.tmp.close)
        self.mod = FakeSync([
            {"hash": "tl1", "name": "PT", "tracker": "https://tracker.privtracker.example/a", "size": 100,
             "progress": 1, "seeding_time": 90000, "downloaded": 100, "uploaded": 250, "ratio": 2.5, "added_on": 2},
            {"hash": "pub1", "name": "Pub on Pi", "tracker": "udp://open.tracker:80", "size": 100, "progress": 1},
            {"hash": "pub2", "name": "Pub only here", "tracker": "udp://open.tracker:80", "size": 100, "progress": 0.4},
            {"hash": "arr1", "name": "Pub Sonarr", "tracker": "udp://open.tracker:80", "size": 100, "progress": 1,
             "category": "tv-sonarr"},
            {"hash": "priv", "name": "Private", "tracker": "https://x", "private": True, "size": 1},
            {"hash": "seed1", "name": "Pub seed only", "tracker": "udp://open.tracker:80", "size": 100,
             "progress": 1, "category": "seed"}],
            synced={"pub1": {"path": self.tmp.name}, "arr1": {"arr_import": True}})
        self.sb = (self.mod, Cfg(), self.mod)

    def test_public_list_never_has_private_or_tl(self):
        items = cl.public_list(self.sb)
        self.assertEqual({i["hash"]: i["on_pi"] for i in items}, {"pub1": True, "pub2": False, "arr1": True})
        self.assertIn("3 public torrents", cl.public_text(items))

    def test_a_copy_with_files_left_out_is_on_the_pi(self):
        """The sync copies only the video of a movie or show (no sample, .nfo): 90 of 120 is all of it."""
        self.mod.t[1]["size"] = 120
        self.assertFalse({i["hash"]: i["on_pi"] for i in cl.public_list(self.sb)}["pub1"])
        self.mod.synced["pub1"]["wanted"] = 90
        self.assertTrue({i["hash"]: i["on_pi"] for i in cl.public_list(self.sb)}["pub1"])

    def test_delete_checks_again(self):
        items = cl.public_list(self.sb)
        self.mod.t[1]["private"] = True                      # changed since the list was shown
        with patch("torrent2._seedbox_changed") as changed:
            res = cl.delete_public(items, self.sb)
        self.assertEqual(self.mod.deleted, ["pub2", "arr1"])
        self.assertEqual(len(res["failed"]), 1)
        self.assertEqual(len(self.mod.logged), 2)
        changed.assert_called_once()

    def test_seed_only_is_never_offered_or_deleted(self):
        self.assertNotIn("seed1", [i["hash"] for i in cl.public_list(self.sb)])
        with patch("torrent2._seedbox_changed"):
            res = cl.delete_public([{"hash": "seed1", "name": "Pub seed only"}], self.sb)
        self.assertEqual(self.mod.deleted, [])
        self.assertEqual(res["failed"], [["Pub seed only", "seed only now: kept"]])

    def test_tl_list(self):
        rows = cl.pt_list(self.sb)
        self.assertEqual([r["hash"] for r in rows], ["tl1"])
        text = cl.pt_text(rows)
        self.assertIn("1d 1h", text)
        self.assertIn("ratio 2.50", text)

    def test_ask(self):
        store = {"sb": cl.public_list(self.sb)}
        self.assertIn("aren't on the Pi", cl._ask("sba", store)[0])
        self.assertNotIn("aren't on the Pi", cl._ask("sbp", store)[0])
        self.assertIsNone(cl._ask("dup", {}))


if __name__ == "__main__":
    unittest.main()
