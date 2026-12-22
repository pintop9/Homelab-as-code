"""🩹 Videos whose first bytes are empty are found and healed (brokenfiles.py).

Jellyfin: "0x00 at pos 0 (0x0) invalid as first byte of an EBML number / EBML header parsing
failed". Those files sat in the library before their download finished: qBittorrent makes the
file at full size first and fills it in, so its start is zeros until the first piece arrives.
"""
import json
import os
import tempfile
import time
import unittest
from unittest.mock import patch

import brokenfiles as bf
import downloads_view
import library_sort
import media_host
import torrent2

MB = 1024 * 1024
EBML = bytes.fromhex("1a45dfa3")


def make(path, head=b"", size=60 * MB, mtime=None):
    """A sparse file: `head` at the start, zeros after (what qBittorrent leaves before a piece arrives)."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(head)
        f.truncate(size)
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


class Scanner(unittest.TestCase):
    """SCAN_PY, run the way the bot runs it (media_host.run → python3 - '<json>')."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, self.tmp)
        p = patch.object(media_host, "HOST", "")
        p.start()
        self.addCleanup(p.stop)

    def scan(self, since=0.0, recheck=()):
        return bf._run_scan(bf.scan_args([self.tmp], since, list(recheck)))

    def test_empty_start_is_broken_and_a_real_header_is_not(self):
        bad = make(f"{self.tmp}/Show/Season 4/Show - S04E06.mkv")
        make(f"{self.tmp}/Show/Season 4/Show - S04E01.mkv", EBML + b"\x9f" * 100)
        out = self.scan()
        self.assertEqual([p for p, _ in out["broken"]], [bad])
        self.assertEqual(out["seen"], 2)

    def test_small_files_hidden_folders_and_other_types_are_skipped(self):
        make(f"{self.tmp}/Show/sample.mkv", size=MB)
        make(f"{self.tmp}/.seedbox-incoming/Show/ep.mkv")
        make(f"{self.tmp}/.hermes-trash-20261211-Season 5/ep.mkv")
        make(f"{self.tmp}/Show/ep.mkv.!qB")          # unfinished, already hidden from Plex/Jellyfin
        make(f"{self.tmp}/Show/ep.nfo")
        self.assertEqual(self.scan()["broken"], [])

    def test_only_files_changed_since_the_last_pass_are_read(self):
        make(f"{self.tmp}/old.mkv", mtime=time.time() - 3600)
        new = make(f"{self.tmp}/new.mkv")
        out = self.scan(since=time.time() - 60)
        self.assertEqual([p for p, _ in out["broken"]], [new])

    def test_known_broken_files_are_read_again_and_report_fixed_or_gone(self):
        old = time.time() - 3600
        fixed = make(f"{self.tmp}/fixed.mkv", EBML + b"\x42" * 10, mtime=old)
        still = make(f"{self.tmp}/still.mkv", mtime=old)
        gone = f"{self.tmp}/gone.mkv"
        out = self.scan(since=time.time(), recheck=[fixed, still, gone])
        self.assertEqual(out["ok"], [fixed])
        self.assertEqual(out["gone"], [gone])
        self.assertEqual([p for p, _ in out["broken"]], [still])

    def test_paths_with_quotes_and_spaces(self):
        bad = make(f"{self.tmp}/Rick and Morty/Season 6/A Rick in King Mortur's Mort.mkv")
        self.assertEqual([p for p, _ in self.scan()["broken"]], [bad])


class Pure(unittest.TestCase):
    def setUp(self):
        for p in (patch.object(torrent2, "QBIT_MOVIES_PATH", "/movies_downloads"),
                  patch.object(torrent2, "QBIT_SHOWS_PATH", "/shows_downloads")):
            p.start()
            self.addCleanup(p.stop)

    def test_verdict(self):
        t = {"state": "uploading"}
        self.assertEqual(bf.verdict(None, None), "outside")
        self.assertEqual(bf.verdict(t, {"progress": 0.4, "priority": 1}), "downloading")
        self.assertEqual(bf.verdict(t, {"progress": 1, "priority": 1}), "recheck")
        self.assertEqual(bf.verdict(t, {"progress": 0, "priority": 0}), "skipped")
        self.assertEqual(bf.verdict({"state": "checkingUP"}, {"progress": 1, "priority": 1}), "busy")

    def test_torrent_found_through_the_library_link(self):
        p = "/storage/shows/Yellowstone (2018)/Season 4/Yellowstone (2018) - S04E06.mkv"
        pack = {"hash": "a", "save_path": "/shows_downloads/", "content_path": "/shows_downloads/Yellowstone (2018)"}
        other = {"hash": "b", "save_path": "/shows_downloads/", "content_path": "/shows_downloads/Pluribus"}
        self.assertEqual(bf.torrent_candidates(p, [pack, other]), [pack])
        files = [{"name": "Yellowstone (2018)/Season 4/Yellowstone (2018) - S04E05.mkv"},
                 {"name": "Yellowstone (2018)/Season 4/Yellowstone (2018) - S04E06.mkv", "progress": 1}]
        self.assertIs(bf.match_file(p, pack, files), files[1])

    def test_arr_paths_follow_the_compose_binds(self):
        self.assertEqual(bf.arr_path("/storage/shows/Dexter/Season 1/e.mkv"), ("sonarr", "/shows/Dexter/Season 1/e.mkv"))
        self.assertEqual(bf.arr_path("/storage/movies/Up (2009)/Up.mkv"), ("radarr", "/movies/Up (2009)/Up.mkv"))
        self.assertIsNone(bf.arr_path("/mnt/Giant/x.mkv"))

    def test_scan_command_quotes_its_argument(self):
        cmd = bf.scan_command(bf.scan_args(["/storage/shows"], 0, ["/a/it's.mkv"]))
        self.assertIn("nice -n 19", cmd)
        self.assertIn("'\"'\"'", cmd)       # the quote inside the path is escaped for the shell

    def test_parse_scan_reads_the_last_json_line(self):
        self.assertEqual(bf.parse_scan('warning\n{"broken": [["/x.mkv", 1]], "seen": 3}\n')["broken"], [["/x.mkv", 1]])
        with self.assertRaises(ValueError):
            bf.parse_scan("python3: not found")


class FakeQbit:
    def __init__(self, torrents, files, ext=False):
        self.torrents, self.file_map, self.ext = torrents, files, ext
        self.calls = []

    def downloads(self, *, category=""):
        return self.torrents

    def files(self, h):
        return self.file_map.get(h, [])

    def _call(self, path, form=None):
        self.calls.append((path, form))
        if path == "/api/v2/app/preferences":
            return 200, json.dumps({"incomplete_files_ext": self.ext}).encode()
        if path == "/api/v2/app/setPreferences":
            self.ext = json.loads(form["json"])["incomplete_files_ext"]
        return 200, b""

    def paths(self):
        return [p for p, _ in self.calls]


S = "/storage/shows"


class Round(unittest.TestCase):
    def setUp(self):
        for p in (patch.object(torrent2, "QBIT_MOVIES_PATH", "/movies_downloads"),
                  patch.object(torrent2, "QBIT_SHOWS_PATH", "/shows_downloads"),
                  patch.object(bf, "ROOTS", [S]),
                  patch.object(bf, "KEEP_EXT", True),
                  patch.object(bf, "AUTO_RECHECK", True)):
            p.start()
            self.addCleanup(p.stop)
        self.rescan = patch.object(bf, "rescan").start()
        self.addCleanup(patch.stopall)
        self.pack = {"hash": "a" * 40, "name": "Yellowstone S01-S05 Ghost", "state": "stalledUP",
                     "save_path": "/shows_downloads", "content_path": "/shows_downloads/Yellowstone (2018)"}
        self.dl = {"hash": "b" * 40, "name": "Pluribus S01E09", "state": "downloading",
                   "save_path": "/shows_downloads", "content_path": "/shows_downloads/Pluribus.S01E09.mkv"}
        self.qb = FakeQbit([self.pack, self.dl], {
            "a" * 40: [{"name": "Yellowstone (2018)/Season 4/E06.mkv", "progress": 1, "priority": 1}],
            "b" * 40: [{"name": "Pluribus.S01E09.mkv", "progress": 0.2, "priority": 1}]})
        self.scan_args = []

    def scanner(self, result):
        def scan(args):
            self.scan_args.append(args)
            return dict({"broken": [], "ok": [], "gone": [], "seen": 0}, **result)
        return scan

    def run_round(self, result, st, now=1000.0, lookup=lambda p: None):
        return bf.check_round(scan=self.scanner(result), qb=self.qb, lookup=lookup, state=st, now=now)

    def test_finished_torrent_is_rechecked_once_and_downloading_one_left_alone(self):
        st = {"files": {}, "rechecked": {}}
        broken = [[f"{S}/Yellowstone (2018)/Season 4/E06.mkv", 1], [f"{S}/Pluribus.S01E09.mkv", 1]]
        res = self.run_round({"broken": broken}, st)
        self.assertEqual(res["rechecked"], ["Yellowstone S01-S05 Ghost"])
        self.assertIn(("/api/v2/torrents/recheck", {"hashes": "a" * 40}), self.qb.calls)
        self.assertIn("/api/v2/torrents/start", self.qb.paths())
        self.assertEqual([e["verdict"] for e in res["new"]], ["recheck"])      # downloading: no message
        self.assertEqual(len(st["files"]), 2)
        # still broken on the next pass: no second re-check within 12 h, and no second message
        for e in st["files"].values():
            e["notified"] = True
        self.qb.calls.clear()
        res = self.run_round({"broken": broken}, st, now=2000.0)
        self.assertNotIn("/api/v2/torrents/recheck", self.qb.paths())
        self.assertEqual(res["new"], [])
        res = self.run_round({"broken": broken}, st, now=1000.0 + 13 * 3600)
        self.assertIn("/api/v2/torrents/recheck", self.qb.paths())

    def test_no_auto_recheck_only_reports(self):
        with patch.object(bf, "AUTO_RECHECK", False):
            res = self.run_round({"broken": [[f"{S}/Yellowstone (2018)/Season 4/E06.mkv", 1]]},
                                 {"files": {}, "rechecked": {}})
            self.assertIn("re-check it in qBittorrent", bf.report(res)[0])
        self.assertNotIn("/api/v2/torrents/recheck", self.qb.paths())

    def test_turns_on_the_incomplete_extension_once(self):
        st = {"files": {}, "rechecked": {}}
        self.assertTrue(self.run_round({}, st)["ext_turned_on"])
        self.assertTrue(self.qb.ext)
        self.assertFalse(self.run_round({}, st)["ext_turned_on"])
        self.assertEqual(self.qb.paths().count("/api/v2/app/setPreferences"), 1)

    def test_leaves_the_extension_setting_alone_when_told_to(self):
        with patch.object(bf, "KEEP_EXT", False):
            self.run_round({}, {"files": {}, "rechecked": {}})
        self.assertNotIn("/api/v2/app/setPreferences", self.qb.paths())

    def test_file_outside_qbittorrent_gets_a_sonarr_redownload_button(self):
        p = f"{S}/Dexter New Blood (2021)/Season 1/S01E03.mkv"
        info = {"app": "sonarr", "file_id": 7, "ids": [70], "title": "Dexter: New Blood"}
        res = self.run_round({"broken": [[p, 1]]}, {"files": {}, "rechecked": {}}, lookup=lambda _p: info)
        text, kb = bf.report(res)
        self.assertIn("Sonarr can delete it", text)
        self.assertEqual(kb.inline_keyboard[0][0].callback_data, f"bf:rd:{bf.key_of(p)}")

    def test_fixed_files_leave_the_list_and_trigger_a_rescan(self):
        p = f"{S}/Yellowstone (2018)/Season 4/E06.mkv"
        st = {"files": {bf.key_of(p): {"path": p, "verdict": "recheck", "notified": True}}, "rechecked": {}}
        res = self.run_round({"ok": [p]}, st)
        self.assertEqual(res["healed"], [p])
        self.assertEqual(st["files"], {})
        self.rescan.assert_called_once_with([p])
        self.assertEqual(self.scan_args[0]["recheck"], [p])

    def test_next_pass_starts_where_this_one_began(self):
        st = {"files": {}, "rechecked": {}}
        self.run_round({}, st, now=5000.0)
        self.run_round({}, st, now=6800.0)
        self.assertEqual(self.scan_args[0]["since"], 0)
        self.assertEqual(self.scan_args[1]["since"], 5000.0 - 60)


class ArrRedownload(unittest.TestCase):
    def test_sonarr_deletes_the_one_file_then_searches(self):
        import arr_watchlist
        calls = []
        with patch.object(arr_watchlist, "call", side_effect=lambda app, path, method="GET", body=None: calls.append((app, method, path, body))):
            self.assertEqual(bf.arr_redownload({"app": "sonarr", "file_id": 7, "ids": [70, 71]}), "Sonarr")
        self.assertEqual(calls, [("sonarr", "DELETE", "/api/v3/episodefile/7", None),
                                 ("sonarr", "POST", "/api/v3/command", {"name": "EpisodeSearch", "episodeIds": [70, 71]})])

    def test_lookup_finds_the_episode_file(self):
        import arr_watchlist
        bf._ARR_CACHE.clear()
        data = {"/api/v3/series": [{"id": 3, "title": "Dexter", "path": "/shows/Dexter New Blood (2021)"}],
                "/api/v3/episodefile?seriesId=3": [{"id": 7, "path": "/shows/Dexter New Blood (2021)/Season 1/e3.mkv"}],
                "/api/v3/episode?seriesId=3&episodeFileId=7": [{"id": 70}]}
        with patch.object(arr_watchlist, "api_key", return_value="k"), \
                patch.object(arr_watchlist, "call", side_effect=lambda app, path, **kw: data[path]):
            got = bf.arr_lookup("/storage/shows/Dexter New Blood (2021)/Season 1/e3.mkv")
        self.assertEqual(got, {"app": "sonarr", "file_id": 7, "ids": [70], "title": "Dexter"})


class LibrarySortWaits(unittest.TestCase):
    """Without the .!qB extension a moved, half-downloaded torrent would show up broken."""

    def setUp(self):
        for p in (patch.object(torrent2, "QBIT_MOVIES_PATH", "/movies_downloads"),
                  patch.object(torrent2, "QBIT_SHOWS_PATH", "/shows_downloads"),
                  patch.object(torrent2, "QBIT_CATEGORY", "tg_bot"),
                  patch.object(torrent2, "QBIT_TAG", "tg-bot")):
            p.start()
            self.addCleanup(p.stop)

    def test_waits_for_complete_only_when_the_extension_is_off(self):
        t = {"hash": "c" * 40, "name": "Show S01E01", "save_path": "/downloads", "state": "downloading",
             "progress": 0.3, "category": "", "tags": ""}
        with patch.object(library_sort, "WAIT_FOR_COMPLETE", False):
            self.assertEqual(library_sort.skip_reason(t, {}), "")
        with patch.object(library_sort, "WAIT_FOR_COMPLETE", True):
            self.assertEqual(library_sort.skip_reason(t, {}), "still downloading")
            self.assertEqual(library_sort.skip_reason(dict(t, progress=1, state="stalledUP"), {}), "")


class DeleteKeepsUnfinishedFilesOfOtherTorrents(unittest.TestCase):
    """With .!qB on, another torrent's unfinished file is name.mkv.!qB on disk; deleting a
    torrent that shares the Show folder must not clean it up as a leftover."""

    def test_qb_part_of_another_torrent_survives(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, tmp)
        gone = make(f"{tmp}/Show/Season 1/Show - S01E01.mkv", EBML, size=10)
        junk = make(f"{tmp}/Show/Season 1/Show - S01E01.nfo", b"x", size=1)
        part = make(f"{tmp}/Show/Season 2/Show - S02E01.mkv.!qB", size=10)
        a = {"hash": "a" * 40, "name": "Show S01", "save_path": "/q", "content_path": "/q/Show"}
        b = {"hash": "b" * 40, "name": "Show S02", "save_path": "/q", "content_path": "/q/Show"}

        class Q:
            deleted = False

            def info(self, hashes):
                return [] if self.deleted else [a]

            def files(self, h):
                return [{"name": "Show/Season 1/Show - S01E01.mkv"}] if h == a["hash"] else \
                       [{"name": "Show/Season 2/Show - S02E01.mkv"}]

            def _call(self, path, form=None):
                return 200, b"{}"

            def delete(self, hashes, files):
                self.deleted = True
                os.remove(gone)

            def downloads(self, category=""):
                return [b]

        with patch.object(torrent2, "_get_qbit", return_value=Q()), \
                patch.object(downloads_view, "_qbit_mounts", return_value=[("/q", tmp)]), \
                patch.object(media_host, "HOST", ""), patch.object(downloads_view.time, "sleep"):
            downloads_view.delete_completely([a["hash"]])
        self.assertTrue(os.path.exists(part))
        self.assertFalse(os.path.exists(junk))


if __name__ == "__main__":
    unittest.main()
