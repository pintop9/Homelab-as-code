"""PrivTracker freeleech: Jackett's download factor is read, freeleech results get a badge and a
🆓 Freeleech only button in /dl, /freeleech lists them, and each grab goes to the right folder."""
import json
import unittest
from unittest import mock

import torrent2 as t

PT = {"title": "Show.S01E01.1080p.WEB.H264", "size": 10, "seeders": 90, "peers": 3, "magnet": "",
      "link": "http://jackett/dl/privtracker/x", "tracker": "PrivTracker", "tracker_id": "privtracker",
      "private": True, "published": 0, "dl_factor": 1.0}
PT_FREE = dict(PT, title="Show.S01E02.1080p.WEB.H264", dl_factor=0.0, ul_factor=1.0)
PUB = dict(PT, title="Show.S01E01.1080p.x265", tracker="1337x", tracker_id="1337x", private=False,
           dl_factor=0.0)   # Jackett marks many public trackers 0 too


def entry(results):
    return {"results": [dict(r) for r in results], "query": "show", "page": 0}


def buttons(kb):
    return [(b.text, b.callback_data) for row in kb.inline_keyboard for b in row]


class Detect(unittest.TestCase):
    def test_only_private_zero_factor_is_freeleech(self):
        self.assertTrue(t.is_freeleech(PT_FREE))
        self.assertFalse(t.is_freeleech(PT))
        self.assertFalse(t.is_freeleech(PUB))
        self.assertFalse(t.is_freeleech(dict(PT, dl_factor=None)))

    def test_jackett_fields_are_parsed(self):
        body = json.dumps({"Results": [{"Title": "Movie.2024.1080p", "Link": "http://x", "TrackerId": "privtracker",
                                        "TrackerType": "private", "DownloadVolumeFactor": 0,
                                        "UploadVolumeFactor": 2, "Category": [2000, 2040, 100014]}]})
        with mock.patch.object(t, "_http_request", return_value=(200, {}, body.encode())):
            _, res, err = t._jackett_search_one("privtracker", "movie")
        self.assertEqual(err, "")
        self.assertEqual((res[0]["dl_factor"], res[0]["ul_factor"]), (0.0, 2.0))
        self.assertEqual(res[0]["categories"], [2000, 2040, 100014])
        self.assertTrue(t.is_freeleech(res[0]))
        self.assertEqual(t.freeleech_badge(res[0]), "🆓 ⬆️ 2x")

    def test_missing_factor_is_not_freeleech(self):
        body = json.dumps({"Results": [{"Title": "Movie.2024.1080p", "Link": "http://x",
                                        "TrackerId": "privtracker", "TrackerType": "private"}]})
        with mock.patch.object(t, "_http_request", return_value=(200, {}, body.encode())):
            _, res, _ = t._jackett_search_one("privtracker", "movie")
        self.assertIsNone(res[0]["dl_factor"])
        self.assertFalse(t.is_freeleech(res[0]))


class SearchView(unittest.TestCase):
    def test_badge_count_and_button(self):
        text, kb = t._build_results_view("tg", entry([PT, PT_FREE, PUB]))
        self.assertIn("🆓 <b>1</b> freeleech", text)
        self.assertEqual(text.count("🆓"), 2)   # the count line + one badge: the public one isn't marked
        self.assertNotIn("<b>Freeleech</b>", text)   # the badge is just the emoji
        self.assertIn(("🆓 Freeleech only (1)", "dl:S:tg:fl"), buttons(kb))
        self.assertIn(("🔐 PrivTracker only (2)", "dl:S:tg:pt"), buttons(kb))

    def test_freeleech_only_filter(self):
        e = entry([PT, PT_FREE, PUB])
        e["src"] = "fl"
        self.assertEqual(t._view_order(e), [1])
        text, kb = t._build_results_view("tg", e)
        self.assertIn("Freeleech only", text)
        self.assertIn(("🌐 All trackers (3)", "dl:S:tg:all"), buttons(kb))

    def test_no_button_without_freeleech(self):
        _, kb = t._build_results_view("tg", entry([PT, PUB]))
        self.assertFalse([b for b in buttons(kb) if b[1].endswith(":fl")])


class FreeleechList(unittest.TestCase):
    def run_find(self, results, ids=("privtracker",), query=""):
        cache = {"ts": 0.0, "ids": set(ids), "titles": {}, "private": {"privtracker"}}
        with mock.patch.object(t, "JACKETT_API_KEY", "k"), \
                mock.patch.object(t, "_configured_cache", cache), \
                mock.patch.object(t, "refresh_configured_indexers"), \
                mock.patch.object(t, "_jackett_search_one", return_value=(200, results, "")) as one:
            out = t.find_freeleech(query)
        return out, one

    def test_keeps_freeleech_and_picks_folders(self):
        movie = dict(PT_FREE, title="Movie.2024.1080p.BluRay", link="http://jackett/dl/privtracker/m",
                     categories=[2000], published=5)
        show = dict(PT_FREE, link="http://jackett/dl/privtracker/s", categories=[5040], published=9)
        (free, checked, err), one = self.run_find([dict(PT), movie, show])
        self.assertEqual(err, "")
        self.assertEqual(checked, 3)
        self.assertEqual([r["title"] for r in free], [show["title"], movie["title"]])   # newest first
        self.assertEqual(free[0]["save_path"], t.QBIT_SHOWS_PATH)
        self.assertEqual(free[1]["save_path"], t.QBIT_MOVIES_PATH)
        self.assertEqual(one.call_args[0][:2], ("privtracker", ""))

    def test_privtracker_not_set_up(self):
        (free, _, err), one = self.run_find([], ids=("1337x",))
        self.assertEqual(free, [])
        self.assertIn("/trackers", err)
        one.assert_not_called()

    def test_title_guess_when_no_category(self):
        self.assertEqual(t._guess_save_path({"title": "Show.S02E01.720p"}), t.QBIT_SHOWS_PATH)
        self.assertEqual(t._guess_save_path({"title": "Movie.2024.1080p", "categories": [2040]}),
                         t.QBIT_MOVIES_PATH)


class TrackingFolder(unittest.TestCase):
    def test_shows_the_real_folders(self):
        e = {"save_path": "", "results": [{"save_path": "/m"}, {"save_path": "/s"}, {"save_path": "/m"}]}
        self.assertEqual(t._batch_folders(e, [0, 2]), "/m")
        self.assertEqual(t._batch_folders(e, [0, 1]), "/m + /s")
        text, _ = t._track_view("tg", {"items": [], "phase": "send", "path": t._batch_folders(e, [0, 1])})
        self.assertIn("/m + /s", text)
        self.assertNotIn("(default)", text)

    def test_falls_back_to_the_list_folder(self):
        e = {"save_path": "/dl", "results": [{}, {}]}
        self.assertEqual(t._batch_folders(e, [0, 1]), "/dl")


if __name__ == "__main__":
    unittest.main()
