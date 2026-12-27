"""📊 /ratio: the account ratio from the tracker's own site (PrivTracker page with PT_COOKIE,
BookTracker JSON with BKT_ID), the seedbox qBittorrent's share apart, and Hunt's ratio line."""
import json
import os
import tempfile
import time
import unittest
from unittest import mock

import hunt
import ratio
import torrent2 as t

GiB = 1024 ** 3

# A logged-in PrivTracker-style page: labels as icon titles, values as text (the layout isn't
# documented, so the parser only relies on "label, then a size / number").
PT_PAGE = """<html><head><title>PrivTracker.org</title><script>var up = "Uploaded 1 TB";</script></head>
<body><nav><a href="/torrents/upload">Upload</a> <a href="/browse">Browse</a></nav>
<div class="user-stats">
 <span><i class="fa fa-arrow-up" title="Uploaded"></i> 812.40 GB</span>
 <span><i class="fa fa-arrow-down" data-original-title="Downloaded"></i> 571.90 GB</span>
 <span>Ratio: <b>1.42</b></span>
</div></body></html>"""


class PrivTrackerPage(unittest.TestCase):
    def test_reads_uploaded_downloaded_ratio(self):
        got = ratio.parse_tl_page(PT_PAGE)
        self.assertEqual(got["up"], int(812.40 * GiB))
        self.assertEqual(got["down"], int(571.90 * GiB))
        self.assertAlmostEqual(got["ratio"], 1.42)

    def test_plain_text_labels_and_no_ratio_shown(self):
        page = "<td>Uploaded:</td><td>1.5 TiB</td><td>Downloaded:</td><td>512 GiB</td>"
        got = ratio.parse_tl_page(page)
        self.assertAlmostEqual(got["ratio"], 3.0)   # worked out when the page has none

    def test_infinite_ratio(self):
        page = "Uploaded 10 GB | Downloaded 0 B | Ratio: Inf."
        self.assertIsNone(ratio.parse_tl_page(page)["ratio"])

    def test_a_word_between_label_and_size_doesnt_count(self):
        with self.assertRaises(ValueError):
            ratio.parse_tl_page("Upload rules: Browse 12 GB. Download the app 3 GB.")

    def test_login_page_means_the_cookie_ran_out(self):
        page = '<form action="/user/account/login"><input name="password" type="password"></form>'
        with self.assertRaisesRegex(ValueError, "PT_COOKIE has run out"):
            ratio.parse_tl_page(page)

    def test_cloudflare(self):
        with self.assertRaisesRegex(ValueError, "Cloudflare"):
            ratio.parse_tl_page("<title>Just a moment...</title><script src='/cdn-cgi/challenge-platform'>")

    def test_fetch_without_cookie_says_what_to_add(self):
        with mock.patch.object(ratio, "PT_COOKIE", ""):
            self.assertIn("PT_COOKIE", ratio.fetch_tl()["missing"])

    def test_fetch_redirected_to_login(self):
        with mock.patch.object(ratio, "PT_COOKIE", "tluid=1; tlpass=x"), \
                mock.patch.object(ratio, "_http_get",
                                  return_value=(200, "https://www.privtracker.example/user/account/login/", "", [])):
            self.assertIn("run out", ratio.fetch_tl()["error"])

    def test_profile_url(self):
        with mock.patch.object(ratio, "PT_USERNAME", "some user"):
            self.assertEqual(ratio.pt_url(), "https://www.privtracker.example/profile/some%20user/view")
        with mock.patch.object(ratio, "PT_USERNAME", ""):
            self.assertEqual(ratio.pt_url(), "https://www.privtracker.example/")


class BookTracker(unittest.TestCase):
    def test_json(self):
        body = json.dumps({"username": "u", "classname": "VIP", "ratio": 26.7, "uploaded_bytes": 5635036489461,
                           "downloaded_bytes": 210957629456, "seedbonus": 99999})
        got = ratio.parse_bkt(body)
        self.assertAlmostEqual(got["ratio"], 5635036489461 / 210957629456)
        self.assertEqual((got["class"], got["bonus"]), ("VIP", 99999))

    def test_html_means_bkt_id_refused(self):
        with self.assertRaisesRegex(ValueError, "home IP"):
            ratio.parse_bkt("<html>login</html>")

    def test_no_username(self):
        with self.assertRaises(ValueError):
            ratio.parse_bkt("{}")

    def test_rotated_bkt_id_is_kept_and_used(self):
        body = json.dumps({"username": "u", "uploaded_bytes": 2, "downloaded_bytes": 1})
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(ratio, "STATE_FILE", os.path.join(d, "ratio_state.json")), \
                mock.patch.object(ratio, "BKT_ID", "first-session-value"):
            with mock.patch.object(ratio, "_http_get", return_value=(
                    200, ratio.BKT_URL, body, ["bkt_id=second-session-value; path=/; HttpOnly"])) as get:
                self.assertAlmostEqual(ratio.fetch_bkt()["ratio"], 2.0)
            self.assertEqual(get.call_args[0][1], "bkt_id=first-session-value")
            self.assertEqual(os.stat(ratio.STATE_FILE).st_mode & 0o777, 0o600)
            with mock.patch.object(ratio, "_http_get", return_value=(200, ratio.BKT_URL, body, [])) as get:
                ratio.fetch_bkt()
            self.assertEqual(get.call_args[0][1], "bkt_id=second-session-value")
            # a new BKT_ID in .env wins over the kept one
            with mock.patch.object(ratio, "BKT_ID", "pasted-again-value"), \
                    mock.patch.object(ratio, "_http_get", return_value=(200, ratio.BKT_URL, body, [])) as get:
                ratio.fetch_bkt()
            self.assertEqual(get.call_args[0][1], "bkt_id=pasted-again-value")


class Seedbox(unittest.TestCase):
    def test_totals_per_tracker(self):
        rows = [{"tracker": "https://tracker.privtracker.example/a/announce", "uploaded": 30, "downloaded": 10},
                {"category": "pt-hunt", "tracker": "", "uploaded": 20, "downloaded": 5},
                {"tracker": "https://t.booktracker.example/tracker.php/x/announce", "uploaded": 7, "downloaded": 1},
                {"tracker": "udp://open.tracker:1337", "uploaded": 999, "downloaded": 999}]
        got = ratio.seedbox_totals(rows)
        # the pt-hunt grab is freeleech (Hunt lists nothing else); the other has no record
        self.assertEqual(got["privtracker"], {"up": 50, "down": 15, "counted": 10, "free": 5,
                                               "unknown": 1, "n": 2})
        self.assertEqual(got["booktracker"]["counted"], 1)
        self.assertNotIn("", got)

    def test_freeleech_left_out_by_tag_and_arr_history(self):
        pt = "https://tracker.privtracker.example/a/announce"
        rows = [{"hash": "aa", "tracker": pt, "tags": "tg-bot,freeleech", "uploaded": 0, "downloaded": 100},
                {"hash": "bb", "tracker": pt, "tags": "tg-bot,not-freeleech", "uploaded": 0, "downloaded": 40},
                {"hash": "cc", "tracker": pt, "tags": "halfleech", "uploaded": 0, "downloaded": 20},
                {"hash": "dd", "tracker": pt, "tags": "", "uploaded": 0, "downloaded": 30},    # Sonarr: freeleech
                {"hash": "ee", "tracker": pt, "tags": "", "uploaded": 90, "downloaded": 10}]   # no record
        got = ratio.seedbox_totals(rows, {"dd": 0.0})
        self.assertEqual(got["privtracker"]["counted"], 40 + 10 + 10)
        self.assertEqual(got["privtracker"]["free"], 100 + 10 + 30)
        self.assertEqual(got["privtracker"]["unknown"], 1)

    def test_line_says_what_was_left_out(self):
        line = ratio.seedbox_line({"up": 6 * GiB, "down": 5 * GiB, "counted": 2 * GiB, "free": 3 * GiB,
                                   "unknown": 2, "n": 7})
        self.assertIn("☁️ Seedbox: 3.00", line)
        self.assertIn("+3.0 GB freeleech, not counted", line)
        self.assertIn("2 with no freeleech record, counted in full", line)


class ArrFlags(unittest.TestCase):
    def test_flag_names(self):
        self.assertEqual(ratio.flag_factor("G_Freeleech"), 0.0)
        self.assertEqual(ratio.flag_factor("G_Scene, G_Halfleech"), 0.5)
        self.assertEqual(ratio.flag_factor("G_Freeleech75"), 0.25)
        self.assertEqual(ratio.flag_factor("G_Scene"), 1.0)
        self.assertEqual(ratio.flag_factor("0"), 1.0)
        self.assertIsNone(ratio.flag_factor(None))
        self.assertIsNone(ratio.flag_factor(""))

    def test_flag_numbers_use_the_apps_own_list(self):
        sonarr = {1: "G_Freeleech", 2: "G_Halfleech", 32: "G_Scene", 64: "G_Freeleech75"}
        self.assertEqual(ratio.flag_factor("33", sonarr), 0.0)
        self.assertEqual(ratio.flag_factor("32", sonarr), 1.0)
        self.assertIsNone(ratio.flag_factor("33", {}))       # can't read the number: no record

    def test_history_records(self):
        recs = [{"eventType": "grabbed", "downloadId": "AAAA", "data": {"indexerFlags": "G_Freeleech"}},
                {"eventType": "grabbed", "downloadId": "AAAA", "data": {"indexerFlags": "0"}},   # older grab
                {"eventType": "grabbed", "downloadId": "BBBB", "data": {"indexer": "PrivTracker"}},
                {"eventType": "downloadFolderImported", "downloadId": "CCCC",
                 "data": {"indexerFlags": "G_Freeleech"}}]
        self.assertEqual(ratio.history_factors(recs), {"aaaa": 0.0})

    def test_arr_off_adds_nothing(self):
        import arr_watchlist
        ratio._arr_cache.update(at=0.0, factors={})
        with mock.patch.object(arr_watchlist, "api_key", return_value=""):
            self.assertEqual(ratio.arr_factors(force=True), {})


class GrabTags(unittest.TestCase):
    def test_private_results_get_their_factor_tag(self):
        pt = {"private": True, "tracker_id": "privtracker"}
        self.assertEqual(t.ratio_tag(dict(pt, dl_factor=0)), "freeleech")
        self.assertEqual(t.ratio_tag(dict(pt, dl_factor=0.5)), "halfleech")
        self.assertEqual(t.ratio_tag(dict(pt, dl_factor=1.0)), "not-freeleech")
        self.assertEqual(t.ratio_tag(dict(pt, dl_factor=None)), "")
        self.assertEqual(t.ratio_tag({"private": False, "tracker_id": "1337x", "dl_factor": 0}), "")

    def test_the_tag_reaches_qbittorrent(self):
        class FakeQbit:
            def __init__(self):
                self.tags = None

            def info(self, hashes):
                return []

            def downloads(self, category=None):
                return []

            def add(self, urls, **kw):
                self.tags = kw.get("tags")
                return {"state": "added"}

        qb = FakeQbit()
        r = {"title": "X", "magnet": "magnet:?xt=urn:btih:" + "a" * 40, "private": True,
             "tracker_id": "privtracker", "dl_factor": 0}
        with mock.patch.object(t, "_verify_in_qbit", return_value={"hash": "a" * 40}):
            out = t._qbit_add_to(qb, r, "sb-movies", "", 0)
        self.assertTrue(out["ok"])
        self.assertEqual(qb.tags, ("freeleech",))


class Screen(unittest.TestCase):
    def snap(self, **kw):
        now = time.time()
        base = {"at": now, "trackers": ["privtracker"], "seedbox_on": True, "seedbox_offline": False,
                "accounts": {"privtracker": {"up": 2 * GiB, "down": GiB, "ratio": 2.0, "at": now - 120}},
                "seedbox": {"privtracker": {"up": 3 * GiB, "down": GiB, "n": 4}}}
        base.update(kw)
        return base

    def test_account_and_seedbox_apart(self):
        text, kb = ratio.render(self.snap())
        self.assertIn("🔐 Account: <b>2.00</b>", text)
        self.assertIn("☁️ Seedbox: 3.00", text)
        self.assertIn("4 torrents", text)
        self.assertIn("2 min ago", text)
        self.assertEqual(kb.inline_keyboard[0][0].callback_data, "rto:ref")

    def test_missing_cookie_and_errors_are_escaped(self):
        acc = {"error": "HTTP 403 <b>", "at": time.time()}
        text, _ = ratio.render(self.snap(accounts={"privtracker": acc}))
        self.assertIn("HTTP 403 &lt;b&gt;", text)

    def test_nothing_set_up(self):
        text, _ = ratio.render(self.snap(trackers=[], seedbox={}))
        self.assertIn("/trackers", text)

    def test_which_trackers(self):
        with mock.patch.dict(t._configured_cache, {"private": {"privtracker"}}), \
                mock.patch.object(ratio, "BKT_ID", ""), mock.patch.object(ratio, "PT_COOKIE", ""):
            self.assertEqual(ratio.trackers_to_show({}), ["privtracker"])
            self.assertEqual(ratio.trackers_to_show({"booktracker": {}}), ["privtracker", "booktracker"])

    def test_account_is_cached(self):
        calls = []
        with mock.patch.dict(ratio.FETCHERS, {"privtracker": lambda: calls.append(1) or {"up": 1, "down": 1, "ratio": 1.0}}):
            ratio._cache.clear()
            ratio.account("privtracker")
            ratio.account("privtracker")
            ratio.account("privtracker", force=True)
        self.assertEqual(len(calls), 2)
        ratio._cache.clear()


class HuntLine(unittest.TestCase):
    def test_hunt_shows_the_account_ratio(self):
        ratio._cache["privtracker"] = {"up": 3 * GiB, "down": 2 * GiB, "ratio": 1.5, "at": time.time()}
        try:
            with mock.patch.object(ratio, "PT_COOKIE", "tluid=1; tlpass=x"):
                line = hunt.ratio_line()
        finally:
            ratio._cache.clear()
        self.assertIn("PrivTracker ratio: 1.50", line)

    def test_no_cookie_no_line(self):
        with mock.patch.object(ratio, "PT_COOKIE", ""):
            self.assertEqual(hunt.ratio_line(), "")
        found = {"free": 1, "checked": 1, "too_big": 0, "no_room": 0, "pct": None, "room": None, "ratio": ""}
        self.assertFalse(any("ratio:" in n for n in hunt.notes(found)))


if __name__ == "__main__":
    unittest.main()
