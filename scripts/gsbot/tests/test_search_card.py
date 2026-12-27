"""The card /dl shows while it searches: the numbers on it add up."""
import asyncio
import re
import unittest
from unittest import mock

import torrent2 as t


def hit(n, site):
    return {"title": f"Endurance 2024 1080p v{n}", "link": f"http://x/{n}", "seeders": 5, "tracker": site}


def answers(ind, query, cats=None):
    """Knaben has 1-3, The Pirate Bay 3-4 (3 is a repeat), YTS nothing, TheRARBG fails."""
    got = {"knaben": (1, 2, 3), "thepiratebay": (3, 4)}.get(ind, ())
    return 200, [hit(n, ind) for n in got], "timed out" if ind == "therarbg" else None


class Card(unittest.TestCase):
    def search(self, queries):
        async def go():
            s = t.JackettSearch(queries)
            s.start()
            await s.wait(10)
            return s, t._render_progress("Endurance · movie", s, 0, "ab")
        with mock.patch.object(t, "indexer_chain", return_value=["knaben", "thepiratebay", "therarbg", "yts"]), \
                mock.patch.object(t, "_jackett_search_one", side_effect=answers), \
                mock.patch.object(t, "_accept_results", side_effect=lambda ind, q, r, must=None: r), \
                mock.patch.dict(t._configured_cache, {"titles": {"knaben": "Knaben"}, "private": set()}):
            return asyncio.run(go())

    def test_the_sites_minus_the_repeats_are_the_total(self):
        _, (text, kb) = self.search(["Endurance"])
        self.assertIn("4 of 4 sites answered", text)
        self.assertIn("✅ Knaben: <b>3</b>", text)
        self.assertIn("✅ thepiratebay: <b>2</b>", text)
        self.assertIn("⚠️ therarbg: no answer", text)
        self.assertIn("➖ yts: nothing", text)
        self.assertIn("<b>4</b> torrents so far <i>(1 repeat left out)</i>", text)
        self.assertIn("Show 4 result(s) now", kb.inline_keyboard[0][0].text)

    def test_two_searches_that_find_the_same_count_it_once(self):
        s, _ = self.search(["Show S02", "Show Season 2"])
        self.assertEqual((s.counts["knaben"], s.counts["thepiratebay"]), (3, 2))

    def test_nothing_answered_yet(self):
        text = t._progress_text("x <y>", [("A", "pending", 0), ("B", "pending", 0)], 0, 1)
        self.assertIn("0 of 2 sites answered", text)
        self.assertIn("⏳ A…", text)
        self.assertIn("x &lt;y&gt;", text)
        self.assertNotIn("left out", text)
        self.assertNotIn("slow site", text)

    def test_a_slow_search_says_how_long_it_can_take(self):
        text = t._progress_text("x", [("A", "ok", 2), ("B", "pending", 0)], 2, 12)
        self.assertIn("A slow site can take up to", text)
        self.assertEqual(len(re.findall("<i>", text)), len(re.findall("</i>", text)))


if __name__ == "__main__":
    unittest.main()
