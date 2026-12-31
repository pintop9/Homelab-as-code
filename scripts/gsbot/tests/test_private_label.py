"""PrivIndex (and other private-indexer) results are clearly labeled, and downloads sent to the
offsite box are tracked on the offsite box's qBittorrent, not the Pi's."""
import json
import os
import time
import tempfile
import unittest
from unittest import mock

import torrent2 as t

PX = {"title": "Show.S01E01.1080p.WEB.H264", "size": 2 * 1024 ** 3, "seeders": 40, "peers": 3,
      "magnet": "", "link": "http://jackett/dl/privindex/x", "url": "http://jackett/dl/privindex/x",
      "tracker": "PrivIndex", "tracker_id": "privindex", "private": True, "published": 0}
PUB = dict(PX, tracker="1337x", tracker_id="1337x", private=False, title="Show.S01E01.720p")


class Labels(unittest.TestCase):
    def test_source_name(self):
        self.assertEqual(t.source_name(PX), "PrivIndex")
        self.assertEqual(t.source_name(dict(PX, tracker="px")), "PrivIndex")   # id wins
        self.assertEqual(t.source_name(PUB), "")
        self.assertEqual(t.source_name(dict(PX, tracker_id="", tracker="")), "private indexer")

    def test_result_line_starts_with_the_tracker(self):
        line = t.format_result(1, dict(PX)).split("\n")[0]
        self.assertIn("🔐 <b><u>PrivIndex</u></b>", line)
        self.assertLess(line.index("PrivIndex"), line.index("Show.S01E01"))

    def test_public_line_has_no_badge(self):
        self.assertNotIn("🔐", t.format_result(1, dict(PUB)))

    def test_counts(self):
        self.assertEqual(t.private_counts([PX, PUB, PX]), [("PrivIndex", 2)])
        self.assertEqual(t.private_counts([PUB]), [])

    def test_indexer_name(self):
        with mock.patch.dict(t._configured_cache, {"titles": {"yts": "YTS"}}):
            self.assertEqual(t.indexer_name("privindex"), "PrivIndex")
            self.assertEqual(t.indexer_name("yts"), "YTS")
            self.assertEqual(t.indexer_name("other"), "other")

    def test_track_line_names_the_tracker(self):
        it = {"idx": 0, "title": PX["title"], "status": "sending", "source": "PrivIndex"}
        self.assertTrue(t._track_line(it).startswith("<b>#1</b> 🔐 <b><u>PrivIndex</u></b>"))

    def test_track_view_says_where_it_went(self):
        trk = {"items": [{"idx": 0, "title": "x", "status": "ok", "source": "PrivIndex",
                          "client": "offsite", "torrent": {}}],
               "phase": "track", "path": t.QBIT_SHOWS_PATH}
        text, _ = t._track_view("tag", trk)
        self.assertIn("On the offsite box", text)
        trk["items"][0]["client"] = "pi"
        with mock.patch.object(t, "offsite_adds_on", return_value=False):
            text, _ = t._track_view("tag", trk)
        self.assertIn("keep it seeding", text)

    def test_jackett_parse_keeps_tracker_id(self):
        body = json.dumps({"Results": [{"Title": "Show S01E01 1080p", "Seeders": 5, "Peers": 1,
                                        "Size": 10, "Link": "http://jackett/dl", "Tracker": "PrivIndex",
                                        "TrackerId": "privindex", "TrackerType": "private"}]})
        with mock.patch.object(t, "_http_request", return_value=(200, {}, body.encode())), \
                mock.patch.object(t, "JACKETT_API_KEY", "k"):
            _status, results, err = t._jackett_search_one("privindex", "show")
        self.assertEqual(err, "")
        self.assertEqual(results[0]["tracker_id"], "privindex")
        self.assertTrue(results[0]["private"])
        self.assertEqual(t.source_name(results[0]), "PrivIndex")


class FakeQbit:
    def __init__(self):
        self.asked = []

    def info(self, hashes):
        self.asked.append(list(hashes))
        return [{"hash": h, "state": "downloading"} for h in hashes]


class OffsiteTracking(unittest.TestCase):
    def test_each_item_polls_its_own_qbit(self):
        pi, sb = FakeQbit(), FakeQbit()
        live = [{"hash": "a", "client": "offsite"}, {"hash": "b", "client": "pi"}, {"hash": "c"}]
        with mock.patch.object(t, "_get_qbit", return_value=pi), \
                mock.patch.object(t, "_get_offsite_qbit", return_value=sb):
            rows = t._poll_items(live)
        self.assertEqual(sorted(r["hash"] for r in rows), ["a", "b", "c"])
        self.assertEqual(sb.asked, [["a"]])
        self.assertEqual(pi.asked, [["b", "c"]])

    def test_failed_poll_marks_nothing_removed(self):
        bad = mock.Mock()
        bad.info.side_effect = RuntimeError("down")
        with mock.patch.object(t, "_get_qbit", return_value=FakeQbit()), \
                mock.patch.object(t, "_get_offsite_qbit", return_value=bad):
            self.assertIsNone(t._poll_items([{"hash": "a", "client": "offsite"}, {"hash": "b"}]))

    def test_add_reports_the_client(self):
        env = os.path.join(tempfile.mkdtemp(), "offsite.env")
        with open(env, "w") as fh:
            fh.write("OFFSITE_QBIT_URL=https://u.s.offsite.example.com/qbittorrent\nOFFSITE_QBIT_USER=me\n"
                     "OFFSITE_QBIT_PASS=pw\n")
        magnet = "magnet:?xt=urn:btih:" + "a" * 40

        class Q:
            def __init__(self):
                self.added = False

            def info(self, hashes):
                return [{"hash": "a" * 40, "name": "x", "state": "downloading"}] if self.added else []

            def downloads(self, category=None):
                return []

            def add(self, urls, **kw):
                self.added = True
                return {"state": "added"}

        for on, want in ((True, "offsite"), (False, "pi")):
            with mock.patch.object(t, "QBIT_OFFSITE", on), mock.patch.object(t, "OFFSITE_ENV", env), \
                    mock.patch.object(t, "QBIT_USER", "admin"), mock.patch.object(t, "QBIT_PASS", "pw"), \
                    mock.patch.object(t, "_get_qbit", return_value=Q()), \
                    mock.patch.object(t, "_get_offsite_qbit", return_value=Q()):
                res = t.qbit_add_verified({"magnet": magnet, "title": "x", "private": True},
                                          save_path=t.QBIT_SHOWS_PATH, verify_seconds=1)
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["client"], want)
            self.assertNotIn("_offsite", res)


import downloads_filter as df   # noqa: E402

PX_PI = {"hash": "1" * 40, "name": "Show.S01E01", "category": "tv-sonarr",
         "tracker": "https://tracker.privindex-cdn.example/a/KEY/announce", "state": "downloading"}
PX_SB = {"hash": "2" * 40, "name": "Movie", "category": "sb-movies", "tracker": "",
         "magnet_uri": "magnet:?xt=urn:btih:2&tr=https%3A%2F%2Ftracker.privindex.example", "_where": "offsite"}
PUB_T = {"hash": "3" * 40, "name": "Other", "category": "radarr", "tracker": "udp://open.example:1337"}


class DownloadsView(unittest.TestCase):
    def test_px_detection(self):
        self.assertTrue(t.is_privindex(PX_PI))
        self.assertTrue(t.is_privindex(PX_SB))          # from the magnet's trackers
        self.assertTrue(t.is_privindex({"category": "px-shows"}))
        self.assertFalse(t.is_privindex(PUB_T))

    def test_only_privindex(self):
        items = [PX_PI, PX_SB, PUB_T]
        self.assertEqual([x["hash"] for x in df.filter_sources(items, ["px"])], [PX_PI["hash"], PX_SB["hash"]])
        # default view keeps every app's downloads, PrivIndex ones included
        self.assertEqual(len(df.filter_sources(items, df.DEFAULT_VIEW_SOURCES)), 3)
        self.assertEqual(df.source_counts(items)["px"], 2)

    def test_offsite_bot_adds_count_as_bot(self):
        self.assertTrue(df.is_bot(PX_SB))
        self.assertFalse(df.is_bot(dict(PX_SB, _where="")))

    def test_badges(self):
        b = df._badges(PX_SB)
        self.assertIn("🔐 <b><u>PrivIndex</u></b>", b)
        self.assertIn("offsite", b)
        self.assertNotIn("PrivIndex", df._badges(PUB_T))

    def test_filter_screen_px_ignores_categories(self):
        f = dict(df._fresh_filter(), src="px")
        self.assertTrue(df.matches(dict(PX_PI, category="px-shows"), f))
        self.assertFalse(df.matches(PUB_T, f))


class OffsiteListing(unittest.TestCase):
    def setUp(self):
        self.env = os.path.join(tempfile.mkdtemp(), "offsite.env")
        with open(self.env, "w") as fh:
            fh.write("OFFSITE_QBIT_URL=https://u.s.offsite.example.com/qbittorrent\nOFFSITE_QBIT_USER=me\n"
                     "OFFSITE_QBIT_PASS=pw\n")
        t._offsite_list.update(ts=0.0, items=[], error="")
        t._offsite_sync.update(rid=0, torrents={})
        t._offsite_hashes.clear()

    def tearDown(self):
        t._offsite_list.update(ts=0.0, items=[], error="")
        t._offsite_sync.update(rid=0, torrents={})
        t._offsite_hashes.clear()

    def _patch(self, pi, sb):
        return [mock.patch.object(t, "OFFSITE_ENV", self.env), mock.patch.object(t, "DOWNLOADS_OFFSITE", True),
                mock.patch.object(t, "QBIT_USER", "admin"), mock.patch.object(t, "QBIT_PASS", "pw"),
                mock.patch.object(t, "_get_qbit", return_value=pi),
                mock.patch.object(t, "_get_offsite_qbit", return_value=sb)]

    def test_merges_and_caches(self):
        pi, sb = mock.Mock(), mock.Mock()
        pi.downloads.return_value = [dict(PUB_T)]
        sb.maindata.return_value = {"rid": 1, "full_update": True,   # same hash on both: listed once
                                    "torrents": {PX_SB["hash"]: dict(PX_SB, _where=None),
                                                 PUB_T["hash"]: dict(PUB_T)}}
        ps = self._patch(pi, sb)
        for p in ps:
            p.start()
        try:
            items = t.qbit_downloads_all()
            t.qbit_downloads_all()
        finally:
            for p in ps:
                p.stop()
        self.assertEqual([x["hash"] for x in items], [PUB_T["hash"], PX_SB["hash"]])
        self.assertEqual(items[1]["_where"], "offsite")
        self.assertEqual(sb.maindata.call_count, 1)     # second call within the TTL used the cache

    def test_offsite_down_still_lists_the_pi(self):
        pi, sb = mock.Mock(), mock.Mock()
        pi.downloads.return_value = [dict(PUB_T)]
        sb.maindata.side_effect = RuntimeError("down")
        ps = self._patch(pi, sb)
        for p in ps:
            p.start()
        try:
            items = t.qbit_downloads_all()
        finally:
            for p in ps:
                p.stop()
        self.assertEqual([x["hash"] for x in items], [PUB_T["hash"]])

    def test_off_without_login(self):
        with mock.patch.object(t, "OFFSITE_ENV", os.path.join(tempfile.mkdtemp(), "none.env")):
            self.assertFalse(t.offsite_listing_on())

    def test_routed_sends_offsite_changes_to_the_offsite(self):
        t._offsite_hashes.add(PX_SB["hash"])
        t._offsite_list.update(ts=time.time(), items=[dict(PX_SB, _where="offsite")])
        pi, sb = mock.Mock(), mock.Mock()
        pi.info.return_value = [dict(PUB_T)]
        sb.info.return_value = [dict(PX_SB)]
        sb.files.return_value = [{"name": "a.mkv"}]
        both = PUB_T["hash"] + "|" + PX_SB["hash"]
        with mock.patch.object(t, "_get_offsite_qbit", return_value=sb):
            q = t.RoutedQbit(pi)
            rows = q.info([PUB_T["hash"], PX_SB["hash"]])
            self.assertEqual(sorted(r["hash"] for r in rows), sorted([PUB_T["hash"], PX_SB["hash"]]))
            self.assertEqual(q.files(PX_SB["hash"]), [{"name": "a.mkv"}])
            q._call("/api/v2/torrents/stop", {"hashes": both})
            q.delete([PX_SB["hash"]], True)
            for call in (lambda: q.set_location([PX_SB["hash"]], "/x"),
                         lambda: q._call("/api/v2/torrents/setLocation", {"hashes": both, "location": "/x"})):
                with self.assertRaises(t.QbitError):
                    call()
            q.delete([PUB_T["hash"]])
            q._call("/api/v2/transfer/setDownloadLimit", {"limit": "0"})
        # each qBittorrent gets only its own torrents
        sb._call.assert_called_once_with("/api/v2/torrents/stop", {"hashes": PX_SB["hash"]})
        pi._call.assert_any_call("/api/v2/torrents/stop", {"hashes": PUB_T["hash"]})
        pi._call.assert_any_call("/api/v2/transfer/setDownloadLimit", {"limit": "0"})
        sb.delete.assert_called_once_with([PX_SB["hash"]], True)
        pi.delete.assert_called_once_with([PUB_T["hash"]], False)
        pi.set_location.assert_not_called()
        # a deleted offsite box torrent leaves the list at once, and the next look refreshes it
        self.assertEqual(t._offsite_list["items"], [])
        self.assertGreaterEqual(time.time() - t._offsite_list["ts"], t.OFFSITE_LIST_TTL)


if __name__ == "__main__":
    unittest.main()
