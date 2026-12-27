"""While the Pi's qBittorrent is off on purpose (/schedule, `qbittorrent=manual`), the background jobs
that only look at it skip their round: no call that must fail, no log line every few minutes."""
import asyncio
import unittest
from unittest import mock

import ai_torrents
import library_sort
import renamer
import scheduler
import torrent2


def parked(on: bool):
    """qbittorrent=manual in the schedule, started from /schedule (on=False) or not (on=True)."""
    return mock.patch.multiple(scheduler, SCHEDULE={"qbittorrent": []},
                               _state={"enabled": True, "manual": [] if on else ["qbittorrent"],
                                       "stopped": {}, "waiting": {}, "last": {}, "checked": 0.0})


class Helper(unittest.TestCase):
    def test_parked_only_while_off_on_purpose(self):
        with parked(True):
            self.assertTrue(torrent2.pi_qbit_parked())
            self.assertEqual(torrent2.pi_qbit_note(), torrent2.PI_QBIT_PARKED_NOTE)
        with parked(False):                                   # started from the bot: watched again
            self.assertFalse(torrent2.pi_qbit_parked())
            self.assertEqual(torrent2.pi_qbit_note(), torrent2.PI_QBIT_DOWN_NOTE)

    def test_no_schedule_means_not_parked(self):
        with mock.patch.object(scheduler, "SCHEDULE", {"kometa": [(170, 420)]}):
            self.assertFalse(torrent2.pi_qbit_parked())

    def test_other_container_name(self):
        with parked(True), mock.patch.dict(torrent2.os.environ, {"QBIT_CONTAINER": "qbit-local"}):
            self.assertFalse(torrent2.pi_qbit_parked())           # the schedule parks "qbittorrent", not this one


class Jobs(unittest.TestCase):
    def run_job(self, job):
        asyncio.run(job(mock.MagicMock()))

    def test_stalled_download_watch(self):
        with mock.patch.object(torrent2, "qbit_downloads", side_effect=AssertionError("called")) as calls:
            with parked(True):
                self.run_job(ai_torrents.monitor_job)             # skipped: qBittorrent is never asked
            self.assertEqual(calls.call_count, 0)
        with parked(False), mock.patch.object(torrent2, "qbit_downloads", side_effect=ConnectionError("down")) as calls:
            self.run_job(ai_torrents.monitor_job)                 # running again: asked (and the error is handled)
            self.assertEqual(calls.call_count, 1)

    def test_library_sort(self):
        with mock.patch.object(library_sort.torrent, "qbit_is_configured", return_value=True), \
                mock.patch.object(library_sort, "sort_round", side_effect=ConnectionError("down")) as rounds:
            with parked(True):
                self.run_job(library_sort._job)
            self.assertEqual(rounds.call_count, 0)
            with parked(False):
                self.run_job(library_sort._job)
            self.assertEqual(rounds.call_count, 1)

    def test_rename_check(self):
        settings = {"auto": True, "baseline": 1.0, "done": []}
        with mock.patch.object(renamer, "load_settings", return_value=settings), \
                mock.patch.object(renamer.torrent, "qbit_is_configured", return_value=True), \
                mock.patch.object(renamer.torrent, "qbit_downloads", side_effect=ConnectionError("down")) as calls:
            with parked(True):
                self.run_job(renamer.auto_job)
            self.assertEqual(calls.call_count, 0)
            with parked(False):
                self.run_job(renamer.auto_job)
            self.assertEqual(calls.call_count, 1)


class BrokenFiles(unittest.TestCase):
    """🩹 The empty-video check goes on without the Pi's qBittorrent while that is off on purpose."""
    P = "/storage/shows/Fargo/Season 1/Fargo - S01E01.mkv"
    TOR = {"hash": "h1", "name": "Fargo", "state": "uploading", "save_path": "/shows_downloads",
           "content_path": "/shows_downloads/Fargo"}

    def setUp(self):
        import brokenfiles
        self.bf = brokenfiles
        self.qb = mock.Mock()
        self.qb._call.return_value = (200, b'{"incomplete_files_ext": true}')
        self.qb.downloads.return_value = [self.TOR]
        self.qb.files.return_value = [{"name": "Fargo/Season 1/Fargo - S01E01.mkv", "progress": 1, "priority": 1}]
        for p in (mock.patch.object(torrent2, "qbit_is_configured", return_value=True),
                  mock.patch.object(torrent2, "_get_qbit", return_value=self.qb),
                  mock.patch.object(torrent2, "QBIT_SHOWS_PATH", "/shows_downloads"),
                  mock.patch.object(brokenfiles, "AUTO_RECHECK", True),
                  mock.patch.object(brokenfiles, "KEEP_EXT", True)):
            self.enterContext(p)
        self.state = {"files": {}, "rechecked": {}, "since": 0}

    def check(self):
        return self.bf.check_round(scan=lambda _a: {"broken": [[self.P, 1]], "ok": [], "gone": []},
                                   lookup=lambda _p: None, state=self.state, now=1000.0,
                                   snapshot=lambda _n: ({}, 1000.0, ""))

    def told(self, res):
        with mock.patch.object(self.bf, "load_state", return_value=self.state), \
                mock.patch.object(self.bf, "save_state"):
            self.bf.mark_notified(res["new"])

    def test_qbittorrent_is_never_asked(self):
        with parked(True):
            res = self.check()
            asyncio.run(self.bf._ext_job(mock.MagicMock()))
        self.assertEqual((self.qb.mock_calls, res["errors"]), ([], []))

    def test_told_while_off_and_told_and_rechecked_once_it_is_back(self):
        with parked(True):
            res = self.check()
            text, _kb = self.bf.report(res)
            self.assertIn("is off", text)
            self.assertNotIn("not in qBittorrent", text)        # nobody could look
            self.told(res)
            self.assertEqual(self.check()["new"], [])           # said once
        with parked(False):
            res = self.check()
            self.assertEqual(res["rechecked"], ["Fargo"])
            self.assertEqual([e["verdict"] for e in res["new"]], ["recheck"])
            self.told(res)
            self.assertEqual(self.check()["new"], [])

    def test_a_file_told_before_is_not_told_again_for_being_off(self):
        with parked(False):
            self.told(self.check())
        with parked(True):
            self.assertEqual(self.check()["new"], [])


if __name__ == "__main__":
    unittest.main()
