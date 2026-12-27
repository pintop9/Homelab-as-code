"""📺 Ready to watch: sent once Plex/Jellyfin list the file, not on a fixed 10-minute wait (ready_watch.py)."""
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock
from unittest.mock import AsyncMock, patch

import ready_watch as rw

SHOW = "/storage/shows/Love Island Australia"
EP = SHOW + "/Season 8/Love.Island.Australia.S08E29.720p.WEB-DL.h264-NoGRP.mp4"


def hist(rid, event="downloadFolderImported", path="/shows/Love Island Australia/Season 8/"
         "Love.Island.Australia.S08E29.720p.WEB-DL.h264-NoGRP.mp4"):
    return {"id": rid, "eventType": event, "series": {"title": "Love Island Australia"},
            "data": {"importedPath": path, "size": "977642291"}}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        rw.reset_for_tests()
        gone = rw._gone           # only asked about the test's own folder, never this machine's library
        p = [patch.object(rw, "_gone", side_effect=lambda f: f.startswith(self.tmp) and gone(f)),
             patch.object(rw, "STATE_FILE", os.path.join(self.tmp, "s.json")),
             patch.object(rw, "_unmap", side_effect=lambda app, c: c.replace("/shows", "/storage/shows", 1)),
             patch.object(rw, "GROUP_SECONDS", 45), patch.object(rw, "RESCAN_SECONDS", 120),
             patch.object(rw, "MAX_WAIT_SECONDS", 900)]
        for x in p:
            x.start()
            self.addCleanup(x.stop)


class History(Base):
    def test_only_new_imports_are_taken(self):
        recs = [hist(12), hist(11, event="grabbed"), hist(9)]
        new, top = rw.imports_from_history("sonarr", recs, 10)
        self.assertEqual(top, 12)
        self.assertEqual([n["path"] for n in new], [EP])
        self.assertEqual(new[0]["key"], SHOW)       # grouped by show, not season
        self.assertEqual(new[0]["title"], "Love Island Australia")
        self.assertEqual(new[0]["size"], 977642291)

    def test_first_poll_starts_from_now(self):
        import arr_watchlist
        with patch.object(arr_watchlist, "api_key", side_effect=lambda a: "k" if a == "sonarr" else ""), \
                patch.object(arr_watchlist, "call", return_value={"records": [hist(5)]}):
            self.assertEqual(rw.poll_arr(), 0)         # the past isn't announced
            self.assertEqual(rw.state()["arr_last"]["sonarr"], 5)
        with patch.object(arr_watchlist, "api_key", side_effect=lambda a: "k" if a == "sonarr" else ""), \
                patch.object(arr_watchlist, "call", return_value={"records": [hist(6), hist(5)]}):
            self.assertEqual(rw.poll_arr(force=True), 1)
        self.assertTrue(rw.is_claimed(EP))

    def test_history_is_read_at_most_every_arr_poll_seconds(self):
        import arr_watchlist
        with patch.object(arr_watchlist, "api_key", side_effect=lambda a: "k" if a == "sonarr" else ""), \
                patch.object(arr_watchlist, "call", return_value={"records": [hist(5)]}) as call, \
                patch.object(rw.time, "monotonic", side_effect=[1000.0, 1020.0, 1000.0 + rw.ARR_POLL_SECONDS - 0.01]):
            rw.poll_arr()
            rw.poll_arr()          # 20 s later: too soon, Sonarr isn't asked
            self.assertEqual(call.call_count, 1)
            rw.poll_arr()          # a tick a hair before ARR_POLL_SECONDS: still read
            self.assertEqual(call.call_count, 2)

    def test_quiet_history_leaves_the_state_file_alone(self):
        import arr_watchlist
        with patch.object(arr_watchlist, "api_key", side_effect=lambda a: "k" if a == "sonarr" else ""), \
                patch.object(arr_watchlist, "call", return_value={"records": [hist(5)]}):
            rw.poll_arr()
            with patch.object(rw, "_save") as save:
                self.assertEqual(rw.poll_arr(force=True), 0)
            save.assert_not_called()


class Paging(Base):
    """More than one page of imports since the last read, read whole or tried again."""

    def poll(self, pages, last=100):
        """poll_arr with fake history pages (an Exception = that page can't be read). Returns the paths asked."""
        import arr_watchlist
        asked = []

        def call(_app, path, **_k):
            asked.append(path)
            page = pages[int(path.split("page=")[1].split("&")[0]) - 1]
            if isinstance(page, Exception):
                raise page
            return {"records": page}
        if last is not None:
            rw.state()["arr_last"].setdefault("sonarr", last)
        with patch.object(arr_watchlist, "api_key", side_effect=lambda a: "k" if a == "sonarr" else ""), \
                patch.object(arr_watchlist, "call", side_effect=call):
            self.added = rw.poll_arr(force=True)
        return asked

    @staticmethod
    def page(top, n=50):
        return [hist(i, path=f"/shows/S/Season 1/S.S01E{i}.mkv") for i in range(top, top - n, -1)]

    def test_only_imports_are_asked_for(self):
        self.assertIn("eventType=3", self.poll([self.page(101, 2)])[0])

    def test_a_second_page_is_read_until_the_last_seen_id(self):
        asked = self.poll([self.page(170), self.page(121), self.page(71)])     # 121 is on both: one shifted
        self.assertEqual((len(asked), self.added), (2, 70))
        self.assertEqual(rw.state()["arr_last"]["sonarr"], 170)

    def test_a_page_that_fails_moves_nothing_and_the_next_round_gets_them_all(self):
        self.poll([self.page(170), TimeoutError("slow")])
        self.assertEqual((self.added, rw.state()["arr_last"]["sonarr"]), (0, 100))
        self.poll([self.page(170), self.page(120)])
        self.assertEqual((self.added, rw.state()["arr_last"]["sonarr"]), (70, 170))

    def test_at_most_five_pages(self):
        asked = self.poll([self.page(1000 - 50 * i) for i in range(9)])
        self.assertEqual((len(asked), self.added), (5, 250))
        self.assertEqual(rw.state()["arr_last"]["sonarr"], 1000)

    def test_an_answer_without_records_is_a_failure_not_an_empty_history(self):
        self.poll([None], last=None)
        self.assertNotIn("sonarr", rw.state()["arr_last"])

    def test_a_file_that_is_no_longer_there_is_not_followed(self):
        """A round read again after the import hook renamed the file still names the old one."""
        folder = os.path.join(self.tmp, "Season 1")
        os.makedirs(folder)
        here, gone = os.path.join(folder, "S.S01E02.mkv"), os.path.join(folder, "www.x.org - S.S01E01.mkv")
        open(here, "w").close()
        got = []
        with patch.object(rw, "import_hooks", [lambda items: got.extend(i["path"] for i in items)]):
            self.poll([[hist(102, path=here), hist(101, path=gone)]])
        self.assertEqual((self.added, got), (1, [here]))
        self.assertTrue(rw.is_claimed(here))
        self.assertFalse(rw.is_claimed(gone))


class HostPath(unittest.TestCase):
    """Sonarr's only bind is /storage:/storage; /shows is a symlink inside the container."""

    def setUp(self):
        import brokenfiles
        import mediamounts
        self.bf = brokenfiles
        binds = [{"Destination": "/storage", "Source": "/storage"}, {"Destination": "/config", "Source": "/mnt/c"}]
        self.enterContext(patch.object(mediamounts, "inspect", return_value=(True, binds, "")))
        self.enterContext(patch.object(brokenfiles, "_ARR_MOUNTS", {}))

    def test_a_path_no_bind_matches_uses_the_known_library_folders(self):
        for f in (rw._unmap, self.bf.arr_to_host):
            self.assertEqual(f("sonarr", "/shows/Dexter/e.mkv"), "/storage/shows/Dexter/e.mkv", f.__name__)
            self.assertEqual(f("radarr", "/movies/Up/Up.mkv"), "/storage/movies/Up/Up.mkv", f.__name__)
            self.assertEqual(f("sonarr", "/storage/shows/Dexter/e.mkv"), "/storage/shows/Dexter/e.mkv", f.__name__)
            self.assertEqual(f("sonarr", "/elsewhere/e.mkv"), "/elsewhere/e.mkv", f.__name__)

    def test_a_real_bind_still_wins(self):
        import mediamounts
        binds = [{"Destination": "/shows", "Source": "/data/tv"}]
        with patch.object(mediamounts, "inspect", return_value=(True, binds, "")):
            for f in (rw._unmap, self.bf.arr_to_host):
                self.assertEqual(f("sonarr", "/shows/Dexter/e.mkv"), "/data/tv/Dexter/e.mkv", f.__name__)


class FailedScans(Base):
    def scans_at(self, results, times, servers=("jellyfin",), listed=None):
        """Run step() at each time; results: what scan() answers in turn ("ok" after that)."""
        rw.track([{"path": EP, "title": "X", "key": SHOW, "size": 1}])
        t0, out, left = rw.state()["items"][EP]["added"], [], list(results)
        for t in times:
            def scan(s, _f, full=False, t=t):
                out.append((t, full))
                return left.pop(0) if left else "ok"
            with patch.object(rw, "servers", return_value=list(servers)), patch.object(rw, "scan", side_effect=scan), \
                    patch.dict(rw.LISTERS, {s: lambda: listed or set() for s in servers}):
                rw.step(t0 + t)
        return out

    TIMES = (1, 20, 60, 122, 140, 243, 260, 364, 485, 606, 727)
    DOWN = "jellyfin scan failed: URLError: refused"

    def test_a_scan_that_failed_is_repeated_three_times_at_most(self):
        self.assertEqual([t for t, _ in self.scans_at([self.DOWN] * 9, self.TIMES)], [1, 122, 243, 364])

    def test_a_file_that_is_only_not_listed_yet_gets_the_one_rescan(self):
        self.assertEqual(self.scans_at([], self.TIMES), [(1, False), (122, True)])

    def test_once_a_repeat_worked_there_are_no_more(self):
        self.assertEqual([t for t, _ in self.scans_at(["ok", self.DOWN, "ok"], self.TIMES)], [1, 122, 243])

    def test_what_counts_as_failed(self):
        import mediamounts
        for how, want in (("Plex unreachable: URLError: x", True), ("scan failed: HTTPError: x", True),
                          ("no Plex library contains /x", False), ("no PLEX_TOKEN", False)):
            with patch.object(mediamounts, "scan_host_path", return_value=(False, how)):
                self.assertEqual(rw.scan_failed("plex", rw.scan("plex", "/x")), want, how)
        with patch.object(mediamounts, "scan_host_path", return_value=(True, "Movies: /movies/Plex unreachable (2020)")):
            self.assertFalse(rw.scan_failed("plex", rw.scan("plex", "/x")))
        with patch.object(rw, "_jf_req", side_effect=OSError("refused")), \
                patch.object(rw, "_jf_path", side_effect=lambda p: p):
            self.assertTrue(rw.scan_failed("jellyfin", rw.scan("jellyfin", "/x")))


class Step(Base):
    def run_step(self, now, plex, jelly=None, servers=("plex",)):
        scans = []
        with patch.object(rw, "servers", return_value=list(servers)), \
                patch.object(rw, "scan", side_effect=lambda s, f, full=False: scans.append((s, f, full)) or "ok"), \
                patch.dict(rw.LISTERS, {"plex": lambda: plex, "jellyfin": lambda: jelly}):
            return rw.step(now), scans

    def test_sent_when_plex_lists_it(self):
        rw.track([{"path": EP, "title": "Love Island Australia", "key": SHOW, "size": 1, "kind": "show"}])
        t0 = rw.state()["items"][EP]["added"]
        out, scans = self.run_step(t0 + 1, plex=set())
        self.assertEqual(out, [])
        self.assertEqual(scans, [("plex", os.path.dirname(EP), False)])   # targeted scan at once
        out, scans = self.run_step(t0 + 21, plex={os.path.basename(EP)})
        self.assertEqual(out, [])                                           # waits for more episodes
        out, scans = self.run_step(t0 + 50, plex={os.path.basename(EP)})
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["seen"], {"plex": True})
        self.assertEqual(int(out[0]["waited"]), 21)                        # listed 21 s after import
        self.assertFalse(rw.state()["items"])
        self.assertTrue(rw.is_claimed(EP))

    def test_sent_when_the_first_server_lists_it_then_warns_once_about_the_other(self):
        """2026-12-25: Dexter played in one server minutes before "Ready to watch", which waited for both."""
        rw.track([{"path": EP, "title": "Love Island Australia", "key": SHOW, "size": 1}])
        t0 = rw.state()["items"][EP]["added"]
        name = {os.path.basename(EP)}
        both = ("plex", "jellyfin")
        self.assertEqual(self.run_step(t0 + 1, plex=name, jelly=set(), servers=both)[0], [])   # settling
        out, _ = self.run_step(t0 + 60, plex=name, jelly=set(), servers=both)
        self.assertEqual(len(out), 1)                                      # plays in Plex: told now
        self.assertEqual(out[0]["seen"], {"plex": True, "jellyfin": False})
        self.assertEqual(int(out[0]["waited"]), 1)
        html, _ = rw.message(out[0], lambda n: f"{n}B", lambda s: s, "now")
        self.assertIn("Ready to watch", html)
        self.assertIn("✅ Plex · ⏳ Jellyfin", html)
        self.assertIn("Jellyfin is still adding it", html)
        self.assertTrue(rw.is_claimed(EP))
        out, scans = self.run_step(t0 + 130, plex=name, jelly=set(), servers=both)
        self.assertEqual(out, [])                                          # never told twice
        self.assertEqual(scans, [("jellyfin", "", True)])                 # one full refresh, Plex already has it
        out, _ = self.run_step(t0 + 901, plex=name, jelly=None, servers=both)
        self.assertEqual(len(out), 1)
        self.assertTrue(out[0]["late"])
        html, _ = rw.message(out[0], lambda n: f"{n}B", lambda s: s, "now")
        self.assertIn("Jellyfin still doesn't list", html)
        self.assertNotIn("Ready to watch", html)
        self.assertFalse(rw.state()["items"])
        self.assertEqual(self.run_step(t0 + 960, plex=name, jelly=None, servers=both)[0], [])

    def test_the_slower_server_listing_it_later_says_nothing_more(self):
        rw.track([{"path": EP, "title": "X", "key": SHOW, "size": 1}])
        t0 = rw.state()["items"][EP]["added"]
        name, both = {os.path.basename(EP)}, ("plex", "jellyfin")
        self.assertEqual(len(self.run_step(t0 + 50, plex=set(), jelly=name, servers=both)[0]), 1)
        self.assertEqual(self.run_step(t0 + 70, plex=name, jelly=name, servers=both)[0], [])
        self.assertFalse(rw.state()["items"])

    def test_listed_nowhere_goes_out_after_the_longest_wait(self):
        rw.track([{"path": EP, "title": "X", "key": SHOW, "size": 1}])
        t0 = rw.state()["items"][EP]["added"]
        both = ("plex", "jellyfin")
        self.assertEqual(self.run_step(t0 + 60, plex=set(), jelly=set(), servers=both)[0], [])
        out, _ = self.run_step(t0 + 901, plex=set(), jelly=None, servers=both)
        html, _ = rw.message(out[0], lambda n: f"{n}B", lambda s: s, "now")
        self.assertIn("⚠️ Plex · ⚠️ Jellyfin", html)
        self.assertIn("didn't list it within 15 min", html)
        self.assertFalse(rw.state()["items"])

    def test_no_servers_set_up_sends_after_group_window(self):
        rw.track([{"path": EP, "title": "X", "key": SHOW}])
        t0 = rw.state()["items"][EP]["added"]
        self.assertEqual(self.run_step(t0 + 10, plex=None, servers=())[0], [])
        self.assertEqual(len(self.run_step(t0 + 46, plex=None, servers=())[0]), 1)

    def test_same_file_twice_is_tracked_once(self):
        self.assertEqual(rw.track([{"path": EP, "title": "X", "key": SHOW}]), 1)
        self.assertEqual(rw.track([{"path": EP, "title": "X", "key": SHOW}]), 0)


class FolderScanHandsOver(unittest.IsolatedAsyncioTestCase):
    async def test_folder_scan_leaves_arr_imports_and_hands_over_the_rest(self):
        import gsbot2
        d = tempfile.mkdtemp()
        rw.reset_for_tests()
        other = os.path.join(d, "Other.S01E01.mkv")
        open(other, "w").close()
        pending = {d: {"title": "Other", "files": [other], "last": 0}}
        saved = {}
        with patch.object(rw, "STATE_FILE", os.path.join(d, "s.json")), \
                patch.object(rw, "ENABLED", True), \
                patch.object(gsbot2, "scan_videos", return_value={EP: 1}), \
                patch.object(gsbot2, "load_json", side_effect=lambda f, dflt: {} if f == gsbot2.VIDEO_SNAPSHOT_FILE else pending), \
                patch.object(gsbot2, "save_json", side_effect=lambda f, v: saved.__setitem__(f, v)), \
                patch.object(gsbot2, "_active_download_names", return_value=[]), \
                patch.object(gsbot2, "broadcast", new_callable=AsyncMock) as bc:
            rw.track([{"path": EP, "title": "Love Island Australia", "key": SHOW}])
            await gsbot2.check_videos(SimpleNamespace(), {})
        bc.assert_not_called()                                   # nothing sent before Plex has it
        self.assertNotIn(SHOW, saved[gsbot2.VIDEO_PENDING_FILE])  # the arr import isn't picked up twice
        self.assertIn(other, rw.state()["items"])                 # the rest waits for Plex here

    async def test_slow_reads_do_not_run_on_the_event_loop(self):
        import threading
        import gsbot2
        d, main, off = tempfile.mkdtemp(), threading.get_ident(), {}
        path = os.path.join(d, "Other.S01E01.mkv")
        open(path, "w").close()

        def note(name, result):
            return lambda *_a: off.__setitem__(name, threading.get_ident() != main) or result
        rw.reset_for_tests()
        with patch.object(rw, "STATE_FILE", os.path.join(d, "s.json")), patch.object(rw, "ENABLED", True), \
                patch.object(gsbot2, "scan_videos", return_value={path: 1}), \
                patch.object(gsbot2, "load_json", side_effect=lambda f, dflt: {} if f == gsbot2.VIDEO_SNAPSHOT_FILE
                             else {d: {"title": "Other", "files": [path], "last": 0}}), \
                patch.object(gsbot2, "save_json"), \
                patch.object(gsbot2, "VIDEO_GROUP_QUIET_SECONDS", -1), \
                patch.object(rw, "is_claimed", side_effect=note("is_claimed", False)), \
                patch.object(gsbot2, "_active_download_names", side_effect=note("downloads", [])):
            await gsbot2.check_videos(SimpleNamespace(), {})
        self.assertEqual(off, {"is_claimed": True, "downloads": True})

    async def test_a_failed_history_read_does_not_skip_the_waiting_files(self):
        import gsbot2
        with patch.object(rw, "poll_arr", side_effect=RuntimeError("state")), \
                patch.object(rw, "step", return_value=[]) as step:
            await gsbot2.ready_watch_job(SimpleNamespace())
        step.assert_called_once()


if __name__ == "__main__":
    unittest.main()
