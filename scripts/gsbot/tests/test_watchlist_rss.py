"""Followed shows' optional RSS source (EPISODEFEED_RSS_URL): it grabs only the show's own
quality, like the Jackett pass, and the seen-list keeps the newest guids when it's trimmed."""
import asyncio
import json
import os
import tempfile
import unittest
from unittest import mock

import watchlist as wl


def show(quality="1080p", **kw):
    return dict({"id": "1", "name": "Severance", "quality": quality, "from": [2, 1], "got": [],
                 "tries": {}, "gave_up": [], "paused": False}, **kw)


def item(title, guid=None):
    return {"title": title, "link": "magnet:?xt=urn:btih:" + (guid or title), "guid": guid or title}


class RssPass(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.seen_file = os.path.join(self.tmp.name, "seen.json")
        self.added = []

        async def add(res, save_path=None):
            self.added.append(res["title"])
            return {"ok": True}
        for p in (mock.patch.object(wl, "RSS_FEED_URL", "http://feed"),
                  mock.patch.object(wl, "WATCHLIST_SEEN_FILE", self.seen_file),
                  mock.patch.object(wl.torrent, "qbit_add_verified_async", add)):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)

    def run_pass(self, items, shows):
        with mock.patch.object(wl, "_fetch_rss_items", return_value=items):
            return asyncio.run(wl._rss_pass({"shows": shows}))

    def test_a_1080p_follow_skips_a_2160p_item_and_takes_the_1080p_one(self):
        s = show("1080p")
        got = self.run_pass([item("Severance.S02E03.2160p.WEB.x265"),
                             item("Severance.S02E03.1080p.WEB.x264")], [s])
        self.assertEqual(self.added, ["Severance.S02E03.1080p.WEB.x264"])
        self.assertEqual([g["key"] for g in got], ["s02e03"])
        self.assertEqual(s["got"], ["s02e03"])

    def test_a_lower_quality_or_unmarked_item_is_skipped(self):
        self.run_pass([item("Severance.S02E03.720p.WEB"), item("Severance.S02E03.WEB")], [show("1080p")])
        self.assertEqual(self.added, [])

    def test_a_2160p_follow_takes_4k_and_any_takes_everything(self):
        self.run_pass([item("Severance.S02E03.4K.WEB")], [show("2160p")])
        self.run_pass([item("Severance.S02E04.720p.WEB")], [show("any")])
        self.assertEqual(self.added, ["Severance.S02E03.4K.WEB", "Severance.S02E04.720p.WEB"])

    def test_the_seen_list_keeps_the_newest_guids(self):
        old = [f"old-{i}" for i in range(3000)]
        with open(self.seen_file, "w") as f:
            json.dump({"seen": old}, f)
        self.run_pass([item("Other.Show.S01E01.1080p", guid="new-1"),
                       item("Other.Show.S01E02.1080p", guid="new-2")], [show()])
        with open(self.seen_file) as f:
            seen = json.load(f)["seen"]
        self.assertEqual(len(seen), 3000)
        self.assertEqual(seen[-2:], ["new-1", "new-2"])
        self.assertEqual(seen[0], "old-2")      # the two oldest went, in order
        self.assertNotIn("old-0", seen)

    def test_a_seen_guid_is_not_grabbed_again(self):
        with open(self.seen_file, "w") as f:
            json.dump({"seen": ["g1"]}, f)
        self.run_pass([item("Severance.S02E03.1080p.WEB", guid="g1")], [show()])
        self.assertEqual(self.added, [])


if __name__ == "__main__":
    unittest.main()
