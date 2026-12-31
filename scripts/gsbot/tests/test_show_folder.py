"""A season pack goes to Shows even when the bot took the search for a movie, and "Wrong folder" works
for downloads on the offsite box too."""
import unittest
from unittest import mock

import torrent2 as t

S1 = "Arcane.S01.COMPLETE.720p.NF.WEBRip.x264-GalaxyTV"
S2 = "Arcane.S02.COMPLETE.720p.NF.WEBRip.x264-GalaxyTV"
SHOWS, MOVIES = t.QBIT_SHOWS_PATH, t.QBIT_MOVIES_PATH


def entry(*titles, detected="no TV show with that name", media="movie"):
    return {"results": [{"title": x} for x in titles], "media_type": media, "detected": detected,
            "save_path": t._save_path_for_media(media)}


class PackFolder(unittest.TestCase):
    def folder(self, e, picks):
        t._apply_folders(e, picks)
        return t._batch_folders(e, picks)

    def test_season_packs_go_to_shows(self):
        e = entry(S1, S2)
        self.assertEqual(self.folder(e, [0, 1]), SHOWS)
        self.assertEqual(e["media_type"], "show")

    def test_a_movie_picked_with_a_pack_stays_a_movie(self):
        e = entry("Arcane.2024.1080p.BluRay", S1)
        self.folder(e, [0, 1])
        self.assertEqual((e["media_type"], e["save_path"]), ("movie", MOVIES))
        self.assertEqual(e["results"][1]["save_path"], SHOWS)
        self.assertNotIn("save_path", e["results"][0])

    def test_names_that_only_look_like_a_season(self):
        for name in ("S1m0ne.2002.1080p", "Stalag.17.1953", "Dune.Part.Two.2024.2160p", "The.Four.Seasons.1981"):
            self.assertEqual(self.folder(entry(name), [0]), MOVIES, name)

    def test_episode_and_season_names(self):
        for name in ("X.S01E02.720p", "X S01 E02", "X Season 1 Complete", "X.S01-S02.1080p"):
            self.assertEqual(self.folder(entry(name), [0]), SHOWS, name)

    def test_the_users_choice_stands(self):
        for why in ("you picked it", "you switched it"):
            self.assertEqual(self.folder(entry(S1, detected=why), [0]), MOVIES)


class WrongFolder(unittest.TestCase):
    def switch(self, home=(), items=None, fail=None):
        e = entry(S1, S2)
        e["tracking"] = {"items": items or [{"status": "ok", "hash": "a" * 40, "client": "offsite"},
                                            {"status": "ok", "hash": "b" * 40, "client": "offsite"}]}
        qb = mock.Mock()
        qb._call.side_effect = fail
        with mock.patch.object(t, "_get_offsite_qbit", return_value=qb), \
                mock.patch.object(t, "_offsite_changed"), \
                mock.patch.object(t, "offsite_local_path", side_effect=lambda h: "/x" if h in home else ""):
            return t.switch_media_type(e), qb._call.call_args_list

    def test_offsite_downloads_get_the_shows_category(self):
        (new, moved, err), calls = self.switch()
        self.assertEqual((new, moved, err), ("show", 2, ""))
        self.assertEqual(calls[-1], mock.call("/api/v2/torrents/setCategory",
                                              {"hashes": "a" * 40 + "|" + "b" * 40, "category": "sb-shows"}))

    def test_already_copied_ones_are_said_not_skipped(self):
        (_, moved, err), calls = self.switch(home=("a" * 40, "b" * 40))
        self.assertEqual((moved, calls), (0, []))
        self.assertIn("2 already copied to the Pi", err)

    def test_copied_and_cleaned_off_the_offsite(self):
        (_, moved, err), _ = self.switch(home=("a" * 40,), items=[{"status": "removed", "hash": "a" * 40}])
        self.assertEqual(moved, 0)
        self.assertIn("1 already copied to the Pi", err)

    def test_offsite_down_is_said(self):
        (_, moved, err), _ = self.switch(fail=t.QbitError("can't reach it"))
        self.assertEqual((moved, err), (0, "can't reach it"))



class Card(unittest.TestCase):
    """The "Copy to the Pi?" question says the folder, and switches it before anything is sent."""

    def card(self, e, picks):
        text, kb = t._copy_question_view("abcd1234", e, picks)
        data = {b.callback_data.rsplit(":", 1)[1]: b.text for row in kb.inline_keyboard for b in row}
        self.assertTrue(all(len(b.callback_data.encode()) <= 64 for row in kb.inline_keyboard for b in row))
        return text, data

    def test_says_folder_and_reason(self):
        text, data = self.card(entry(S1), [0])
        self.assertIn("Goes to: <b>📺 Shows</b> <i>(season or episode in the name)</i>", text)
        self.assertEqual(data["movie"], "🔄 Wrong, it's a 🎬 Movie")
        self.assertNotIn("show", data)
        text, data = self.card(entry("Dune.1984.1080p"), [0])
        self.assertIn("Goes to: <b>🎬 Movies</b> <i>(no TV show with that name)</i>", text)
        self.assertEqual(data["show"], "🔄 Wrong, it's a 📺 Show")

    def test_looking_at_the_card_changes_nothing(self):
        e = entry(S1)
        self.card(e, [0])
        self.assertEqual(e, entry(S1))

    def test_switch_wins_over_the_name(self):
        e = entry(S1)
        t._set_pick_folder(e, [0], "movie")
        self.assertIn("Goes to: <b>🎬 Movies</b> <i>(you switched it)</i>", self.card(e, [0])[0])
        t._apply_folders(e, [0])
        self.assertEqual((e["media_type"], t._batch_folders(e, [0])), ("movie", MOVIES))

    def test_switch_makes_wrong_folder_offer_the_other_one(self):
        e = entry("Arcane.1080p")
        t._set_pick_folder(e, [0], "show")
        t._apply_folders(e, [0])
        self.assertEqual((e["media_type"], t._batch_folders(e, [0])), ("show", SHOWS))
        t.switch_media_type(e)
        self.assertEqual((e["media_type"], t._batch_folders(e, [0])), ("movie", MOVIES))

    def test_mixed_picks_show_each_folder(self):
        text, data = self.card(entry("Arcane.2024.1080p", S1), [0, 1])
        self.assertIn("→ 🎬 Movies", text)
        self.assertIn("→ 📺 Shows", text)
        self.assertEqual((data["movie"], data["show"]), ("📂 Put all in 🎬 Movies", "📂 Put all in 📺 Shows"))

    def test_audiobook_has_no_switch(self):
        e = entry("Book", media="audiobook", detected="")
        text, data = self.card(e, [0])
        self.assertIn("🎧 Audiobooks", text)
        self.assertFalse({"movie", "show"} & set(data))
        t._apply_folders(e, [0])
        self.assertEqual(t._batch_folders(e, [0]), t.QBIT_AUDIOBOOKS_PATH)


if __name__ == "__main__":
    unittest.main()
