"""Site tags such as "www.UIndex.com - " are dropped from names (renamer + what the bot shows)."""
import unittest

import renamer


class SiteTags(unittest.TestCase):
    CASES = {
        "www.UIndex.com    -    The.Bear.S03E01.1080p.mkv": "The.Bear.S03E01.1080p.mkv",
        "www.uindex.com - Dune 2021": "Dune 2021",
        "www.UIndex.org    -    Oppenheimer.2023": "Oppenheimer.2023",
        "[www.uindex.com] Dune.2021": "Dune.2021",
        "Dune.2021.1080p-www.uindex.com": "Dune.2021.1080p",
        "Dune 2021 (www.uindex.com)": "Dune 2021",
        "www.uindex.com_Dune.2021": "Dune.2021",
        "www.uindex.com.Dune.2021.mkv": "Dune.2021.mkv",     # the domain no longer eats the whole name
        "Dune.2021.[uindex]": "Dune.2021",
        "UIndex - Dune 2021": "Dune 2021",
        "www.1337x.to.Movie.2020.mkv": "Movie.2020.mkv",
        "[EZTVx.to] Show.S01E01": "Show.S01E01",
        "Reindex.2020": "Reindex.2020",
        "Dune.2021.mkv": "Dune.2021.mkv",
    }

    def test_strip_site_tags(self):
        for raw, want in self.CASES.items():
            with self.subTest(raw=raw):
                self.assertEqual(renamer.strip_site_tags(raw), want)
                self.assertEqual(renamer.strip_foreign(raw), want)

    def test_shown_name_keeps_other_scripts_and_never_empties(self):
        self.assertEqual(renamer.shown_name("www.uindex.com - Grüße 2021"), "Grüße 2021")
        self.assertEqual(renamer.shown_name("www.uindex.com"), "www.uindex.com")

    def test_parse_movie_from_uindex_name(self):
        self.assertEqual(renamer.parse_movie("www.UIndex.com.Dune.2021.1080p.BluRay.mkv"), ("Dune", 2021))


if __name__ == "__main__":
    unittest.main()
