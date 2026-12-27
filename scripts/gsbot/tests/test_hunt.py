"""🏹 /hunt: popular PrivTracker freeleech to seed on the seedbox. Found by PrivTracker's freeleech
tag across a few searches, ranked by seeders then leechers,
too big / no room left out, grabs go to the seed-only seedbox category, stale lists are refused."""
import asyncio
import time
import unittest
from types import SimpleNamespace
from unittest import mock

import hunt
import torrent2 as t

GB = 1e9
BASE = {"size": int(2 * GB), "magnet": "", "tracker": "PrivTracker", "tracker_id": "privtracker",
        "private": True, "published": 0, "dl_factor": 0.0, "ul_factor": 1.0}


def res(title, seeds, peers, gb=2.0, **kw):
    return dict(BASE, title=title, seeders=seeds, peers=peers, size=int(gb * GB),
                link=f"http://jackett/dl/privtracker/{title}", **kw)


class Rank(unittest.TestCase):
    def test_leechers_from_jackett_peers(self):
        self.assertEqual(hunt.leechers({"seeders": 10, "peers": 25}), 15)   # Peers counts seeders too
        self.assertEqual(hunt.leechers({"seeders": 10, "peers": 4}), 4)     # already leechers
        self.assertEqual(hunt.leechers({}), 0)

    def test_most_seeders_first_then_leechers(self):
        a, b, c, d = res("A", 500, 510), res("B", 50, 250), res("C", 80, 280), res("D", 80, 90)
        picks, _, _ = hunt.pick([a, b, c, d], None)
        self.assertEqual([r["title"] for r in picks], ["A", "C", "D", "B"])

    def test_too_big_and_no_room_are_left_out(self):
        big, fits, roomless = res("Big", 9, 99, gb=80), res("Fits", 9, 50, gb=3), res("Roomless", 9, 60, gb=20)
        picks, too_big, no_room = hunt.pick([big, fits, roomless], room=10 * GB)
        self.assertEqual([r["title"] for r in picks], ["Fits"])
        self.assertEqual((too_big, no_room), (1, 1))

    def test_limit(self):
        with mock.patch.object(hunt, "HUNT_LIMIT", 2):
            picks, _, _ = hunt.pick([res(str(i), i, i * 3) for i in range(5)], None)
        self.assertEqual(len(picks), 2)


class Find(unittest.TestCase):
    def test_needs_the_seedbox(self):
        with mock.patch.object(t, "seedbox_adds_on", return_value=False), \
                mock.patch.object(t, "find_freeleech") as ff:
            out = hunt.find()
        self.assertIn("QBIT_SEEDBOX=on", out["error"])
        ff.assert_not_called()

    def test_marks_picks_seed_only_and_searches_the_freeleech_tag(self):
        free = [res("A", 50, 60), res("B", 5, 9)]
        with mock.patch.object(t, "seedbox_adds_on", return_value=True), \
                mock.patch.object(t, "find_freeleech", return_value=(free, 40, "")) as ff, \
                mock.patch.object(hunt, "seedbox_room", return_value=(500 * GB, 75.0)):
            out = hunt.find()
        # one tag search for every category, then movies and TV on their own (deeper list)
        self.assertEqual([c.args for c in ff.call_args_list],
                         [("tags:FREELEECH", []), ("tags:FREELEECH", ["2000"]), ("tags:FREELEECH", ["5000"])])
        self.assertTrue(all(c.kwargs["raw"] for c in ff.call_args_list))
        self.assertEqual([r["title"] for r in out["picks"]], ["A", "B"])   # the same torrent once
        self.assertTrue(all(r["seedbox_category"] == "pt-hunt" and r["checked_at"] for r in out["picks"]))
        text = " ".join(hunt.notes(out))
        self.assertIn("2 PrivTracker freeleech", text)
        self.assertIn("75% full", text)
        self.assertIn("never copied to the Pi", text)

    def test_falls_back_to_newest_when_the_tag_search_finds_none(self):
        calls = []

        def ff(query, cats, raw=False, seen=None):
            calls.append(query)
            if not query:   # 30 newest, the same ones in every search (they overlap)
                seen.update(f"t{i}" for i in range(30))
            return ([] if query else [res("New", 3, 4)]), 30, ""
        with mock.patch.object(t, "seedbox_adds_on", return_value=True), \
                mock.patch.object(t, "find_freeleech", ff), \
                mock.patch.object(hunt, "seedbox_room", return_value=(None, None)):
            out = hunt.find()
        self.assertEqual(calls, ["tags:FREELEECH"] * 3 + [""] * 3)
        self.assertEqual([r["title"] for r in out["picks"]], ["New"])
        self.assertIn("1 of 30 newest", " ".join(hunt.notes(out)))   # not 90

    def test_one_failed_search_is_skipped_all_failed_is_an_error(self):
        def ff(query, cats, raw=False, seen=None):
            if cats == ["2000"]:
                return [], 0, "timeout"
            seen.update({"a", "b"} if cats else {"a", "b", "c"})
            return [res("A", 9, 9)], 5, ""
        with mock.patch.object(t, "find_freeleech", ff):
            free, checked, err = hunt.search("tags:FREELEECH")
        self.assertEqual((len(free), checked, err), (1, 3, ""))   # a, b, c once each
        with mock.patch.object(t, "find_freeleech", return_value=([], 0, "API key rejected")):
            self.assertEqual(hunt.search("tags:FREELEECH")[2], "API key rejected")

    def test_query_off_means_newest_uploads(self):
        with mock.patch.object(hunt, "HUNT_QUERY", "off"), \
                mock.patch.object(t, "seedbox_adds_on", return_value=True), \
                mock.patch.object(t, "find_freeleech", return_value=([], 10, "")) as ff, \
                mock.patch.object(hunt, "seedbox_room", return_value=(None, None)):
            hunt.find()
        self.assertEqual({c.args[0] for c in ff.call_args_list}, {""})
        self.assertEqual(ff.call_count, 3)

    def test_freeleech_search_takes_categories(self):
        cache = {"ts": 0.0, "ids": {"privtracker"}, "titles": {}, "private": {"privtracker"}}
        with mock.patch.object(t, "JACKETT_API_KEY", "k"), \
                mock.patch.object(t, "_configured_cache", cache), \
                mock.patch.object(t, "refresh_configured_indexers"), \
                mock.patch.object(t, "_jackett_search_one", return_value=(200, [], "")) as one:
            t.find_freeleech("", [])
            self.assertIsNone(one.call_args[0][2])               # every category
            t.find_freeleech("")
            self.assertEqual(one.call_args[0][2], t.FREELEECH_CATEGORIES)   # /freeleech unchanged

    def test_raw_query_skips_the_title_word_check(self):
        cache = {"ts": 0.0, "ids": {"privtracker"}, "titles": {}, "private": {"privtracker"}}
        hit = dict(res("Some.Movie.2024", 40, 50), indexer="privtracker")
        with mock.patch.object(t, "JACKETT_API_KEY", "k"), \
                mock.patch.object(t, "_configured_cache", cache), \
                mock.patch.object(t, "refresh_configured_indexers"), \
                mock.patch.object(t, "_jackett_search_one", return_value=(200, [hit], "")):
            seen = set()
            self.assertEqual(len(t.find_freeleech("tags:FREELEECH", [], raw=True, seen=seen)[0]), 1)
            self.assertEqual(len(seen), 1)
            self.assertEqual(len(t.find_freeleech("tags:FREELEECH", [])[0]), 0)   # titles lack "tags"


class Grab(unittest.TestCase):
    def add(self, r, seedbox_on=True):
        qb = mock.Mock()
        with mock.patch.object(t, "seedbox_adds_on", return_value=seedbox_on), \
                mock.patch.object(t, "_get_seedbox_qbit", return_value=qb), \
                mock.patch.object(t, "_qbit_add_to", return_value={"ok": True}) as add:
            out = t._qbit_add_verified(r, save_path=None, category=None, verify_seconds=0)
        return out, add

    def test_goes_to_the_seed_only_category(self):
        out, add = self.add(res("A", 5, 50, seedbox_category="pt-hunt", checked_at=time.time()))
        self.assertTrue(out["ok"])
        self.assertEqual(add.call_args[0][2], "pt-hunt")

    def test_stale_list_is_refused(self):
        out, add = self.add(res("A", 5, 50, seedbox_category="pt-hunt", checked_at=time.time() - 3600))
        self.assertFalse(out["ok"])
        self.assertIn("Hunt again", out["error"])
        add.assert_not_called()

    def test_never_to_the_pi(self):
        out, add = self.add(res("A", 5, 50, seedbox_category="pt-hunt", checked_at=time.time()), False)
        self.assertFalse(out["ok"])
        add.assert_not_called()

    def test_other_grabs_unchanged(self):
        _, add = self.add(res("A", 5, 50))
        self.assertEqual(add.call_args[0][2], t._seedbox_category(None))


class Screen(unittest.TestCase):
    def test_list_and_tracking_view(self):
        free = [res("Popular.Movie.2024.1080p", 30, 330), res("Quiet.Show.S01E01.720p", 5, 9)]
        edits = []

        async def edit(msg, text, **kw):
            edits.append((text, kw.get("reply_markup")))
        ctx = SimpleNamespace(user_data={}, bot=SimpleNamespace(username="bot"))
        with mock.patch.object(t, "seedbox_adds_on", return_value=True), \
                mock.patch.object(t, "find_freeleech", return_value=(free, 12, "")), \
                mock.patch.object(hunt, "seedbox_room", return_value=(None, None)), \
                mock.patch.object(t, "_edit_msg", edit):
            asyncio.run(hunt._run(SimpleNamespace(chat_id=1, message_id=2), ctx))
        text, kb = edits[-1]
        self.assertIn("Freeleech hunt", text)
        self.assertIn("Most seeders first", text)
        self.assertLess(text.index("Popular.Movie"), text.index("Quiet.Show"))
        self.assertTrue(all(len(b.callback_data.encode()) <= 64 for row in kb.inline_keyboard for b in row))
        trk = {"items": [], "phase": "send", "path": "/x", "seed_only": "pt-hunt"}
        tv, _ = t._track_view("tg", trk)
        self.assertIn("Seedbox only", tv)
        self.assertNotIn("comes home", tv)

    def test_nothing_found(self):
        edits = []

        async def edit(msg, text, **kw):
            edits.append(text)
        with mock.patch.object(t, "seedbox_adds_on", return_value=True), \
                mock.patch.object(t, "find_freeleech", return_value=([res("Big", 1, 9, gb=99)], 12, "")), \
                mock.patch.object(hunt, "seedbox_room", return_value=(None, None)), \
                mock.patch.object(t, "_edit_msg", edit):
            asyncio.run(hunt._run(SimpleNamespace(), SimpleNamespace(user_data={}, bot=None)))
        self.assertIn("No freeleech worth grabbing", edits[-1])
        self.assertIn("over 30 GB", edits[-1])

    def test_menu_button(self):
        import menu
        self.assertEqual(menu.ITEMS["hnt"][2], "hunt")



class Room(unittest.TestCase):
    """seedbox_room: the sync's hourly disk check, ignored once it's old (the sync isn't running)."""
    def room(self, at):
        import json, os, tempfile
        d = tempfile.mkdtemp()
        os.makedirs(os.path.join(d, "seedbox-sync"))
        with open(os.path.join(d, "seedbox-sync", "state.json"), "w") as fh:
            json.dump({"usage": {"used": 500 * GB, "at": at}}, fh)
        env = os.path.join(d, "seedbox.env")
        with open(env, "w") as fh:
            fh.write("SEEDBOX_QUOTA_GB=2000\n")
        with mock.patch.dict("os.environ", {"XDG_STATE_HOME": d}), mock.patch.object(t, "SEEDBOX_ENV", env):
            return hunt.seedbox_room()

    def test_fresh_check_counts(self):
        free, pct = self.room(time.time() - 600)
        self.assertEqual(round(pct), 25)
        self.assertEqual(round(free / GB), 1500)

    def test_old_check_is_unknown(self):
        self.assertEqual(self.room(time.time() - 2 * 86400), (None, None))


class NothingFound(unittest.TestCase):
    def test_reason_is_only_what_was_left_out(self):
        found = {"picks": [], "free": 3, "checked": 9, "too_big": 0, "no_room": 0, "room": 10 * GB,
                 "pct": 50.0, "newest": False, "ratio": "📊 Ratio 1.2", "error": ""}
        msg = mock.AsyncMock()
        with mock.patch.object(hunt, "find", return_value=found), \
                mock.patch.object(t, "_edit_msg", new=mock.AsyncMock()) as edit:
            asyncio.run(hunt._run(msg, SimpleNamespace()))
        text = edit.call_args[0][1]
        self.assertNotIn("Ratio", text)
        self.assertNotIn("full", text)
        found["too_big"] = 2
        with mock.patch.object(hunt, "find", return_value=found), \
                mock.patch.object(t, "_edit_msg", new=mock.AsyncMock()) as edit:
            asyncio.run(hunt._run(msg, SimpleNamespace()))
        self.assertIn("Left out: 2 over", edit.call_args[0][1])

if __name__ == "__main__":
    unittest.main()
