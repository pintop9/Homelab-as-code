"""A release uploaded long before its episode aired is a fake (watchlist.drop_too_early)."""
import sys
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import watchlist  # noqa: E402


def at(text):
    return datetime.fromisoformat(text).timestamp()


class TooEarly(unittest.TestCase):
    AIRED = "2026-12-25T12:00:00+00:00"

    def titles(self, results, airstamp=AIRED):
        return [r["title"] for r in watchlist.drop_too_early(results, airstamp)]

    def test_the_fakes_of_2026_12_25_are_left_out(self):
        results = [{"title": "ETHEL", "published": at("2026-12-22T10:36:00+00:00")},
                   {"title": "GH0STY", "published": at("2026-12-20T14:09:00+00:00")},
                   {"title": "CAKES", "published": at("2026-12-25T08:07:00+00:00")}]   # hours before: normal
        self.assertEqual(self.titles(results), ["CAKES"])

    def test_no_upload_date_or_air_time_keeps_it(self):
        results = [{"title": "a", "published": 0}, {"title": "b"}]
        self.assertEqual(self.titles(results), ["a", "b"])
        self.assertEqual(self.titles([{"title": "c", "published": 1}], ""), ["c"])


if __name__ == "__main__":
    unittest.main()
