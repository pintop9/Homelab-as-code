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
        p = [patch.object(rw, "STATE_FILE", os.path.join(self.tmp, "s.json")),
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

    def test_waits_for_jellyfin_too_then_rescans_then_gives_up(self):
        rw.track([{"path": EP, "title": "Love Island Australia", "key": SHOW, "size": 1}])
        t0 = rw.state()["items"][EP]["added"]
        name = {os.path.basename(EP)}
        both = ("plex", "jellyfin")
        self.assertEqual(self.run_step(t0 + 1, plex=name, jelly=set(), servers=both)[0], [])
        self.assertEqual(self.run_step(t0 + 60, plex=name, jelly=set(), servers=both)[0], [])
        out, scans = self.run_step(t0 + 130, plex=name, jelly=set(), servers=both)
        self.assertEqual(out, [])
        self.assertEqual(scans, [("jellyfin", "", True)])                 # one full refresh, Plex already has it
        out, _ = self.run_step(t0 + 901, plex=name, jelly=None, servers=both)
        self.assertEqual(out[0]["seen"], {"plex": True, "jellyfin": False})
        html, _ = rw.message(out[0], lambda n: f"{n}B", lambda s: s, "now")
        self.assertIn("✅ Plex", html)
        self.assertIn("⚠️ Jellyfin", html)
        self.assertIn("didn't list it", html)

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


if __name__ == "__main__":
    unittest.main()
