"""With the offsite box set up, ⬇️ Downloads still shows the offsite box's torrents when the Pi's qBittorrent
is stopped (on purpose, once everything downloads on the offsite box), with a note, instead of failing."""
import os
import tempfile
import unittest
from unittest import mock

import torrent2 as t
import downloads_view as dv

SB = {"hash": "d" * 40, "name": "Show.S01E01.1080p", "category": "tv-sonarr", "state": "downloading",
      "progress": 0.5, "size": 100, "dlspeed": 10, "upspeed": 0}
PI = {"hash": "e" * 40, "name": "Local.Movie.2024", "category": "", "state": "uploading",
      "progress": 1.0, "size": 50, "dlspeed": 0, "upspeed": 0}


class PiQbitOff(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        env = os.path.join(self.dir, "offsite.env")
        with open(env, "w") as fh:
            fh.write("OFFSITE_QBIT_URL=https://u.s.offsite.example.com/qbittorrent\nOFFSITE_QBIT_USER=me\n"
                     "OFFSITE_QBIT_PASS=pw\n")
        self.patches = [mock.patch.object(t, "OFFSITE_ENV", env),
                        # this install has a qBittorrent on the Pi (none at all: test_offsite_only.py)
                        mock.patch.object(t, "QBIT_USER", "admin"), mock.patch.object(t, "QBIT_PASS", "pw"),
                        mock.patch.object(t, "DOWNLOADS_OFFSITE", True),
                        mock.patch.object(t, "OFFSITE_SYNC_STATE", os.path.join(self.dir, "none.json"))]
        for p in self.patches:
            p.start()
        self._reset()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self._reset()

    def _reset(self):
        t._offsite_list.update(ts=0.0, items=[], error="")
        t._offsite_hashes.clear()
        t._offsite_sync.update(rid=0, torrents={})
        t._sync_state.update(mtime=None, synced={})
        t._pi_list["error"] = ""

    def _offsite(self, rows=None, fail=False):
        sb = mock.Mock()
        if fail:
            sb.maindata.side_effect = RuntimeError("offsite box down")
        else:   # the offsite box list comes from /sync/maindata: a full update on the first call
            sb.maindata.return_value = {"full_update": True, "rid": 1,
                                        "torrents": {r["hash"]: dict(r) for r in (rows or [SB])}}
        return mock.patch.object(t, "_get_offsite_qbit", return_value=sb)

    def test_pi_off_shows_offsite_with_note(self):
        with self._offsite(), mock.patch.object(t, "qbit_downloads", side_effect=ConnectionError("refused")):
            items = t.qbit_downloads_all()
        self.assertEqual([i["hash"] for i in items], [SB["hash"]])
        self.assertTrue(t.pi_qbit_down())
        self.assertIn(t.PI_QBIT_DOWN_NOTE, dv._header("run", items, [], None))

    def test_pi_off_on_purpose_says_where_to_start_it(self):
        import scheduler
        with self._offsite(), mock.patch.object(t, "qbit_downloads", side_effect=ConnectionError("refused")), \
                mock.patch.object(scheduler, "SCHEDULE", {"qbittorrent": []}), \
                mock.patch.dict(scheduler._state, {"enabled": True, "manual": []}):
            items = t.qbit_downloads_all()
            head = dv._header("run", items, [], None)
        self.assertIn("/schedule", head)
        self.assertNotIn(t.PI_QBIT_DOWN_NOTE, head)

    def test_pi_back_clears_note(self):
        with self._offsite(), mock.patch.object(t, "qbit_downloads", side_effect=ConnectionError("refused")):
            t.qbit_downloads_all()
        t._offsite_list["ts"] = 0.0
        with self._offsite(), mock.patch.object(t, "qbit_downloads", return_value=[dict(PI)]):
            items = t.qbit_downloads_all()
        self.assertEqual({i["hash"] for i in items}, {SB["hash"], PI["hash"]})
        self.assertFalse(t.pi_qbit_down())
        self.assertNotIn(t.PI_QBIT_DOWN_NOTE, dv._header("run", items, [], None))

    def test_both_down_still_errors(self):
        with self._offsite(fail=True), \
                mock.patch.object(t, "qbit_downloads", side_effect=ConnectionError("refused")):
            with self.assertRaises(ConnectionError):
                t.qbit_downloads_all()

    def test_no_offsite_pi_error_unchanged(self):
        with mock.patch.object(t, "DOWNLOADS_OFFSITE", False), \
                mock.patch.object(t, "qbit_downloads", side_effect=ConnectionError("refused")):
            with self.assertRaises(ConnectionError):
                t.qbit_downloads_all()


if __name__ == "__main__":
    unittest.main()
