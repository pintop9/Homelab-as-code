"""Freeleech first on the PrivTracker fallback: followed shows in the bot, and the Freeleech
custom format in Sonarr and Radarr."""
import copy
import unittest
from unittest import mock

import arr_watchlist as aw
import watchlist as wl

PT = {"title": "Show.S01E01.1080p.WEB.H264", "size": 10, "seeders": 90, "peers": 3, "magnet": "",
      "link": "http://jackett/dl/privtracker/x", "tracker": "PrivTracker", "tracker_id": "privtracker",
      "private": True, "published": 0, "dl_factor": 1}
PT_FREE = dict(PT, title="Show.S01E01.1080p.WEB.x265-FL", seeders=5, dl_factor=0)
PT_FREE_720 = dict(PT_FREE, title="Show.S01E01.720p.WEB.x265-FL", seeders=200)
PT_FREE_4K = dict(PT_FREE, title="Show.S01E01.2160p.WEB.x265-FL", seeders=300)
PUB = dict(PT, title="Show.S01E01.1080p.x265", seeders=12, tracker="1337x", tracker_id="1337x",
           private=False, dl_factor=0)


def titles(rs):
    return [r["title"] for r in rs]


class FollowFallback(unittest.TestCase):
    def test_freeleech_beats_normal_of_same_quality(self):
        got = wl.rank_for_follow([PT, PT_FREE], "1080p")
        self.assertEqual(titles(got), [PT_FREE["title"], PT["title"]])

    def test_public_still_first(self):
        got = wl.rank_for_follow([PT, PT_FREE, PUB], "1080p")
        self.assertEqual(got[0]["title"], PUB["title"])

    def test_never_a_worse_quality(self):
        self.assertEqual(wl.rank_for_follow([PT, PT_FREE_720], "1080p")[0]["title"], PT["title"])
        # "any" quality: the normal pick (most seeders) is 1080p, so a 720p freeleech doesn't replace it
        few = dict(PT_FREE_720, seeders=5)
        self.assertEqual(wl.rank_for_follow([PT, few], "any")[0]["title"], PT["title"])

    def test_never_a_different_quality_on_any(self):
        self.assertEqual(wl.rank_for_follow([PT, PT_FREE_4K], "any")[0]["title"], PT_FREE_4K["title"])
        # 4K freeleech led on seeders already; with a normal 4K pick a 1080p freeleech stays behind
        normal_4k = dict(PT, title="Show.S01E01.2160p.WEB", seeders=500)
        self.assertEqual(wl.rank_for_follow([normal_4k, PT_FREE], "any")[0]["title"], normal_4k["title"])

    def test_off(self):
        with mock.patch.object(wl, "PREFER_FREELEECH", False):
            self.assertEqual(wl.rank_for_follow([PT, PT_FREE], "1080p")[0]["title"], PT["title"])

    def test_keeps_every_result(self):
        rs = [PT, PT_FREE, PUB, PT_FREE_720]
        self.assertEqual(sorted(titles(wl.rank_for_follow(rs, "1080p"))), sorted(titles(rs)))


SCHEMA = [
    {"implementation": "ReleaseTitleSpecification", "fields": [{"name": "value", "value": ""}]},
    {"implementation": "IndexerFlagSpecification", "implementationName": "Indexer Flag", "infoLink": "x",
     "negate": False, "required": False,
     "fields": [{"name": "value", "value": 0, "type": "select",
                 "selectOptions": [{"value": 1, "name": "G_Freeleech"}, {"value": 2, "name": "G_Halfleech"},
                                   {"value": 256, "name": "G_Freeleech75"}]}]},
]


class FakeArr:
    def __init__(self, profiles, formats=None, schema=SCHEMA):
        self.profiles = copy.deepcopy(profiles)
        self.formats = formats or []
        self.schema = schema
        self.puts, self.posts = [], []

    def __call__(self, app, path, method="GET", body=None, timeout=30):
        if path == "/api/v3/customformat" and method == "GET":
            return self.formats
        if path == "/api/v3/customformat/schema":
            return copy.deepcopy(self.schema)
        if path == "/api/v3/customformat" and method == "POST":
            self.posts.append(body)
            made = dict(body, id=7)
            self.formats.append(made)
            return made
        if path == "/api/v3/qualityprofile":
            return copy.deepcopy(self.profiles)
        if path.startswith("/api/v3/qualityprofile/") and method == "PUT":
            self.puts.append(body)
            return body
        raise AssertionError(path)


def profile(pid, name, items=None, upgrade=False, cutoff_score=0):
    return {"id": pid, "name": name, "upgradeAllowed": upgrade, "cutoffFormatScore": cutoff_score,
            "minFormatScore": 0, "formatItems": items or []}


class ArrFreeleech(unittest.TestCase):
    def test_spec_uses_the_apps_own_flag_number(self):
        spec = aw.freeleech_spec(SCHEMA)
        self.assertEqual(spec["implementation"], "IndexerFlagSpecification")
        self.assertEqual(spec["fields"][0]["value"], 1)
        self.assertFalse(spec["negate"])
        sonarr = copy.deepcopy(SCHEMA)
        sonarr[1]["fields"][0]["selectOptions"] = [{"value": 32, "name": "Freeleech75"},
                                                  {"value": 1, "name": "Freeleech"}]
        self.assertEqual(aw.freeleech_spec(sonarr)["fields"][0]["value"], 1)

    def test_no_flag_spec_is_an_error(self):
        with self.assertRaises(aw.ArrError):
            aw.freeleech_spec(SCHEMA[:1])

    def test_creates_format_and_scores_profiles(self):
        fake = FakeArr([profile(1, "HD-1080p"), profile(2, "Any", upgrade=True)])
        with mock.patch.object(aw, "call", fake):
            changed, skipped = aw.prefer_freeleech("sonarr")
        self.assertEqual(len(fake.posts), 1)
        self.assertEqual(fake.posts[0]["name"], "Freeleech")
        self.assertEqual(len(fake.puts), 2)
        for p in fake.puts:
            item = next(i for i in p["formatItems"] if i["format"] == 7)
            self.assertEqual(item["score"], aw.FREELEECH_SCORE)
        self.assertEqual(skipped, [])
        self.assertIn("custom format Freeleech added", changed)

    def test_second_run_changes_nothing(self):
        fmt = {"id": 3, "name": "freeleech"}
        fake = FakeArr([profile(1, "HD", [{"format": 3, "name": "Freeleech", "score": aw.FREELEECH_SCORE}])],
                       formats=[fmt])
        with mock.patch.object(aw, "call", fake):
            self.assertEqual(aw.prefer_freeleech("radarr"), ([], []))
        self.assertEqual(fake.posts, [])
        self.assertEqual(fake.puts, [])

    def test_upgrading_profile_left_alone(self):
        fake = FakeArr([profile(1, "Upgrades", upgrade=True, cutoff_score=1000)], formats=[{"id": 3, "name": "Freeleech"}])
        with mock.patch.object(aw, "call", fake):
            changed, skipped = aw.prefer_freeleech("sonarr")
        self.assertEqual((changed, skipped, fake.puts), ([], ["Upgrades"], []))

    def test_own_score_kept(self):
        fake = FakeArr([profile(1, "Mine", [{"format": 3, "name": "Freeleech", "score": -50}])],
                       formats=[{"id": 3, "name": "Freeleech"}])
        with mock.patch.object(aw, "call", fake):
            self.assertEqual(aw.prefer_freeleech("sonarr"), ([], []))
        self.assertEqual(fake.puts, [])


if __name__ == "__main__":
    unittest.main()
