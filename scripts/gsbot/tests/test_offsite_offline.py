"""When the offsite box can't be reached, ⬇️ Downloads keeps what the bot last saw and points to the copy
the offsite box sync made on the Pi; two screens refreshing together ask the offsite box once."""
import json
import os
import tempfile
import threading
import time
import unittest
from unittest import mock

import torrent2 as t
import downloads_filter as df

H = "c" * 40
PX_SB = {"hash": H, "name": "Movie.2024.1080p", "tracker": "https://tracker.privindex.example/a/x/announce",
         "category": "px-movies", "state": "uploading", "progress": 1.0, "size": 100,
         "content_path": "/home/me/downloads/Movie.2024.1080p"}


class OffsiteOffline(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.env = os.path.join(self.dir, "offsite.env")
        with open(self.env, "w") as fh:
            fh.write("OFFSITE_QBIT_URL=https://u.s.offsite.example.com/qbittorrent\nOFFSITE_QBIT_USER=me\n"
                     "OFFSITE_QBIT_PASS=pw\n")
        self.local = os.path.join(self.dir, "movies", "Movie.2024.1080p")
        os.makedirs(os.path.join(self.local, "Subs"))
        for rel, data in (("movie.mkv", b"x" * 90), ("Subs/en.srt", b"y" * 10)):
            with open(os.path.join(self.local, rel), "wb") as fh:
                fh.write(data)
        self.state = os.path.join(self.dir, "state.json")
        with open(self.state, "w") as fh:
            json.dump({"synced": {H: {"name": PX_SB["name"], "category": "px-movies",
                                      "path": self.local, "size": 100}}}, fh)
        self.patches = [mock.patch.object(t, "OFFSITE_ENV", self.env),
                        mock.patch.object(t, "DOWNLOADS_OFFSITE", True),
                        mock.patch.object(t, "OFFSITE_SYNC_STATE", self.state)]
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

    def test_local_path_on_listed_torrents(self):
        sb = mock.Mock()
        sb.maindata.return_value = {"rid": 1, "full_update": True, "torrents": {H: dict(PX_SB)}}
        with mock.patch.object(t, "_get_offsite_qbit", return_value=sb):
            items = t.offsite_downloads()
        self.assertEqual(items[0]["_local_path"], self.local)
        self.assertNotIn("_sb_offline", items[0])

    def test_down_keeps_the_last_list(self):
        sb = mock.Mock()
        sb.maindata.return_value = {"rid": 1, "full_update": True, "torrents": {H: dict(PX_SB)}}
        with mock.patch.object(t, "_get_offsite_qbit", return_value=sb):
            t.offsite_downloads()
            t._offsite_list["ts"] = 0.0          # TTL over
            sb.maindata.side_effect = RuntimeError("down")
            items = t.offsite_downloads()
        self.assertEqual([x["hash"] for x in items], [H])
        self.assertTrue(items[0]["_sb_offline"])
        self.assertTrue(t.on_offsite(H))         # still read-only, still routed

    def test_details_fall_back_to_last_seen(self):
        t._offsite_list.update(items=[dict(PX_SB, _where="offsite")])
        t._offsite_hashes.add(H)
        sb = mock.Mock()
        sb.info.side_effect = RuntimeError("down")
        with mock.patch.object(t, "_get_offsite_qbit", return_value=sb):
            rows = t.RoutedQbit(mock.Mock()).info([H])
        self.assertEqual(rows[0]["state"], "uploading")
        self.assertTrue(rows[0]["_sb_offline"])
        self.assertEqual(rows[0]["_local_path"], self.local)
        text = df.render_item(rows[0])
        self.assertIn("On the Pi", text)
        self.assertIn(self.local, text)
        self.assertIn("offsite box can&#x27;t be reached", text)

    def test_details_from_the_sync_record_alone(self):
        t._offsite_hashes.add(H)                 # listed once, then the list was lost
        sb = mock.Mock()
        sb.info.side_effect = RuntimeError("down")
        with mock.patch.object(t, "_get_offsite_qbit", return_value=sb):
            rows = t.RoutedQbit(mock.Mock()).info([H])
        self.assertEqual(rows[0]["name"], PX_SB["name"])
        self.assertEqual(rows[0]["_local_path"], self.local)

    def test_files_from_the_copy_on_the_pi(self):
        t._offsite_hashes.add(H)
        sb = mock.Mock()
        sb.files.side_effect = RuntimeError("down")
        with mock.patch.object(t, "_get_offsite_qbit", return_value=sb):
            files = t.RoutedQbit(mock.Mock()).files(H)
        self.assertEqual(sorted(f["name"] for f in files),
                         ["Movie.2024.1080p/Subs/en.srt", "Movie.2024.1080p/movie.mkv"])
        self.assertTrue(all(f["progress"] == 1.0 for f in files))

    def test_files_without_a_copy_explains(self):
        os.remove(self.state)
        t._offsite_hashes.add(H)
        sb = mock.Mock()
        sb.files.side_effect = RuntimeError("down")
        with mock.patch.object(t, "_get_offsite_qbit", return_value=sb):
            with self.assertRaises(t.QbitError) as cm:
                t.RoutedQbit(mock.Mock()).files(H)
        self.assertIn("no copy", str(cm.exception))

    def test_two_screens_at_once_ask_once(self):
        sb = mock.Mock()

        def slow(rid=0):
            time.sleep(0.2)
            return {"rid": 1, "full_update": True, "torrents": {H: dict(PX_SB)}}
        sb.maindata.side_effect = slow
        with mock.patch.object(t, "_get_offsite_qbit", return_value=sb):
            threads = [threading.Thread(target=t.offsite_downloads) for _ in range(3)]
            for th in threads:
                th.start()
            for th in threads:
                th.join()
        self.assertEqual(sb.maindata.call_count, 1)


    def test_only_changes_are_asked_for(self):
        H2 = "d" * 40
        sb = mock.Mock()
        sb.maindata.side_effect = [
            {"rid": 1, "full_update": True, "torrents": {H: dict(PX_SB), H2: dict(PX_SB, name="Old")}},
            {"rid": 2, "torrents": {H: {"progress": 0.5, "dlspeed": 1000}}, "torrents_removed": [H2]}]
        with mock.patch.object(t, "_get_offsite_qbit", return_value=sb):
            first = t.offsite_downloads()
            t._offsite_list["ts"] = 1.0      # stale, but listed before: refreshed in the background
            t.offsite_downloads()
            for th in [x for x in threading.enumerate() if x.name == "offsite-list"]:
                th.join(2)
            items = t.offsite_downloads()
        self.assertEqual(len(first), 2)
        self.assertEqual([c.args[0] for c in sb.maindata.call_args_list], [0, 1])
        self.assertEqual([x["hash"] for x in items], [H])
        self.assertEqual(items[0]["progress"], 0.5)
        self.assertEqual(items[0]["name"], PX_SB["name"])       # unchanged fields kept

    def test_live_view_never_waits_on_the_offsite(self):
        sb = mock.Mock()
        sb.maindata.return_value = {"rid": 1, "full_update": True, "torrents": {H: dict(PX_SB)}}
        with mock.patch.object(t, "_get_offsite_qbit", return_value=sb):
            t.offsite_downloads()
            t._offsite_list["ts"] = 1.0

            def slow(rid=0):
                time.sleep(1.0)
                return {"rid": 2, "torrents": {}}
            sb.maindata.side_effect = slow
            start = time.monotonic()
            items = t.offsite_downloads()
            took = time.monotonic() - start
            for th in [x for x in threading.enumerate() if x.name == "offsite-list"]:
                th.join(3)
        self.assertLess(took, 0.3)
        self.assertEqual([x["hash"] for x in items], [H])


if __name__ == "__main__":
    unittest.main()
