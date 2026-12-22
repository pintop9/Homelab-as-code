"""🧠 AI pick (ai_torrents.py) always ends in a download or a reason, and
/discover (discover.py) favours new and trending titles."""
import asyncio
import datetime
import json
import os
import unittest
from unittest.mock import patch

os.environ.setdefault("TELEGRAM_ALLOWED_USER_ID", "1")

import ai_torrents  # noqa: E402
import discover  # noqa: E402
import local_ai  # noqa: E402
import torrent2  # noqa: E402

PROFILE = {"tv_max_res": 2160, "tv_hdr10": True, "tv_hevc": True, "dd": True, "ddp": True,
           "channels": "5.1"}


def _r(title, seeders, size=2_000_000_000):
    return {"title": title, "seeders": seeders, "peers": 1, "size": size, "tracker": "t",
            "magnet": "magnet:?xt=urn:btih:" + format(abs(hash(title)) % (1 << 160), "040x")}


def _movie_entry(results):
    return {"query": "Dune 2021", "parsed": torrent2.parse_dl_query("Dune 2021"), "results": results,
            "page": 0, "media_type": "movie", "save_path": "/m", "by_episode": False,
            "sort": "default", "qf": [], "af": [], "chat_id": 1, "message_id": 10, "notes": []}


class FakeMsg:
    chat_id, message_id = 1, 99

    def __init__(self, log):
        self.log = log

    async def edit_text(self, text, **kw):
        self.log.append(("edit", text, kw.get("reply_markup")))


class FakeChat:
    id = 1

    def __init__(self):
        self.log = []

    async def send_message(self, text, **kw):
        self.log.append(("send", text, kw.get("reply_markup")))
        return FakeMsg(self.log)


class FakeBot:
    username = "bot"

    async def edit_message_text(self, *a, **kw):
        pass


class FakeApp:
    def __init__(self):
        self.tasks = []

    def create_task(self, coro):
        self.tasks.append(coro)
        coro.close()             # don't actually send; just record that it was started


class FakeCtx:
    def __init__(self):
        self.bot, self.application, self.user_data = FakeBot(), FakeApp(), {}


class PickNumbering(unittest.TestCase):
    def test_ids_are_positions_in_the_offered_list(self):
        results = [_r("Dune.2021.CAM", 0), _r("Dune.2021.720p", 5), _r("Dune.2021.2160p.x265", 90)]
        entry = _movie_entry(results)
        cands = [2, 1]                                   # sorted by seeders
        with patch.object(ai_torrents.mp, "load_profile", return_value=PROFILE):
            prompt = ai_torrents.build_pick_prompt(entry, cands)
        self.assertIn("id=1 | Dune.2021.2160p.x265", prompt)
        self.assertIn("id=2 | Dune.2021.720p", prompt)
        picks = ai_torrents.apply_picks(entry, {"picks": [{"id": 1, "why": "4K"}]}, cands)
        self.assertEqual(picks, [(2, "4K")])

    def test_bad_ids_and_shapes_are_ignored(self):
        entry = _movie_entry([_r("a", 5), _r("b", 5)])
        self.assertEqual(ai_torrents.apply_picks(entry, {"picks": [{"id": 9}, "x", {"id": "z"}]}, [0, 1]), [])
        self.assertEqual(ai_torrents.apply_picks(entry, ["not", "a", "dict"], [0, 1]), [])


class RulePicks(unittest.TestCase):
    def test_movie_skips_cam_and_dead_releases(self):
        results = [_r("Dune.2021.HDCAM.x264", 500), _r("Dune.2021.2160p.WEB-DL.DDP5.1.x265", 1),
                   _r("Dune.2021.1080p.BluRay.DDP5.1.x265", 60)]
        with patch.object(ai_torrents.mp, "load_profile", return_value=PROFILE):
            picks = ai_torrents.rule_picks(_movie_entry(results), [0, 1, 2])
        self.assertEqual([i for i, _ in picks], [2])

    def test_season_pack_preferred(self):
        results = [_r("Show.S01E01.1080p.WEB.x265", 50), _r("Show.S01E02.1080p.WEB.x265", 50),
                   _r("Show.S01.1080p.WEB.x265", 40)]
        entry = dict(_movie_entry(results), media_type="show", by_episode=True,
                     parsed={"season": 1, "title": "show"})
        with patch.object(ai_torrents.mp, "load_profile", return_value=PROFILE):
            picks = ai_torrents.rule_picks(entry, [0, 1, 2])
        self.assertEqual([i for i, _ in picks], [2])

    def test_rule_picks_never_select_cam_or_fewer_than_three_seeders(self):
        results = [_r("Dune.2021.HDCAM.x264", 500),
                   _r("Dune.2021.2160p.WEB-DL.x265", 2)]
        with patch.object(ai_torrents.mp, "load_profile", return_value=PROFILE):
            self.assertEqual(ai_torrents.rule_picks(_movie_entry(results), [0, 1]), [])

    def test_season_fallback_does_not_choose_other_season_or_complete_pack(self):
        results = [_r("Show.S02E01.1080p.WEB.x265", 80),
                   _r("Show.Complete.Series.1080p.WEB.x265", 90)]
        entry = dict(_movie_entry(results), media_type="show", by_episode=True,
                     parsed={"season": 1, "title": "show"})
        with patch.object(ai_torrents.mp, "load_profile", return_value=PROFILE):
            self.assertEqual(ai_torrents.rule_picks(entry, [0, 1]), [])


class AIPickDownloads(unittest.TestCase):
    def _run(self, ask, auto=True):
        results = [_r("Dune.2021.720p.WEB.x264", 5), _r("Dune.2021.1080p.BluRay.DDP5.1.x265", 60)]
        entry = _movie_entry(results)
        ctx, chat = FakeCtx(), FakeChat()
        with patch.object(local_ai, "ask", ask), \
                patch.object(ai_torrents.mp, "load_profile", return_value=PROFILE), \
                patch.object(torrent2, "qbit_is_configured", return_value=True):
            ok = asyncio.run(ai_torrents._ai_pick(ctx, chat, "t1", entry, auto=auto))
        return ok, entry, ctx, chat

    def test_ai_pick_sends_to_qbittorrent(self):
        async def ask(prompt, **kw):
            return json.dumps({"picks": [{"id": 1, "why": "best"}], "note": ""}), "🔵 Local · m"
        ok, entry, ctx, chat = self._run(ask)
        self.assertTrue(ok)
        self.assertTrue(entry["sending"])
        self.assertEqual(entry["selected"], [1])          # id 1 = best-seeded candidate
        self.assertEqual(len(ctx.application.tasks), 1)   # _send_batch started
        self.assertFalse(entry["ai_busy"])
        self.assertIn("Sending to qBittorrent", chat.log[-1][1])

    def test_ai_off_falls_back_to_rules_and_still_sends(self):
        async def ask(prompt, **kw):
            raise local_ai.AIUnavailable("PC is off")
        ok, entry, ctx, chat = self._run(ask)
        self.assertTrue(ok)
        self.assertEqual(entry["selected"], [1])
        self.assertEqual(len(ctx.application.tasks), 1)
        self.assertIn("picked by the rules", chat.log[-1][1])

    def test_unexpected_ai_error_falls_back_too(self):
        async def ask(prompt, **kw):
            raise TypeError("old SDK: unexpected keyword 'fallbacks'")
        ok, entry, ctx, _ = self._run(ask)
        self.assertTrue(ok)
        self.assertEqual(len(ctx.application.tasks), 1)

    def test_nonempty_invalid_ai_ids_trigger_rules_fallback(self):
        async def ask(prompt, **kw):
            return json.dumps({"picks": [{"id": 999, "why": "bad id"}], "note": ""}), "🔵 Local · m"
        ok, entry, ctx, chat = self._run(ask)
        self.assertTrue(ok)
        self.assertEqual(entry["selected"], [1])
        self.assertEqual(len(ctx.application.tasks), 1)
        self.assertIn("invalid candidate IDs", chat.log[-1][1])

    def test_explicit_empty_ai_picks_do_not_force_rules_selection(self):
        async def ask(prompt, **kw):
            return json.dumps({"picks": [], "note": "No suitable release"}), "🔵 Local · m"
        ok, entry, ctx, chat = self._run(ask)
        self.assertFalse(ok)
        self.assertEqual(ctx.application.tasks, [])
        self.assertIn("No suitable release", chat.log[-1][1])

    def test_select_only_when_not_auto(self):
        async def ask(prompt, **kw):
            return json.dumps({"picks": [{"id": 1, "why": "best"}], "note": ""}), "🔵 Local · m"
        ok, entry, ctx, chat = self._run(ask, auto=False)
        self.assertTrue(ok)
        self.assertFalse(entry.get("sending"))
        self.assertEqual(ctx.application.tasks, [])
        kb = chat.log[-1][2]
        self.assertEqual(kb.inline_keyboard[0][0].callback_data, "dl:d:t1")


class DiscoverRecent(unittest.TestCase):
    TODAY = datetime.date(2026, 12, 4)

    def _keep(self, r, kind="movie", genre=18):
        cutoff = discover.recent_cutoff(self.TODAY).isoformat()
        return discover.keep_recent(kind, genre, r, cutoff, self.TODAY.isoformat())

    def test_cutoff(self):
        self.assertEqual(discover.recent_cutoff(self.TODAY), datetime.date(2026 - discover.RECENT_YEARS, 12, 4))
        self.assertEqual(discover.recent_cutoff(datetime.date(2028, 2, 29)).day, 28)

    def test_old_unreleased_and_wrong_genre_are_dropped(self):
        good = {"release_date": "2026-05-01", "genre_ids": [18], "vote_count": 900, "vote_average": 7.4}
        self.assertTrue(self._keep(good))
        self.assertFalse(self._keep(dict(good, release_date="1994-09-23")))   # old classic
        self.assertFalse(self._keep(dict(good, release_date="2027-03-01")))   # not out yet
        self.assertFalse(self._keep(dict(good, genre_ids=[35])))              # other genre
        self.assertFalse(self._keep(dict(good, genre_ids=[18, 16])))          # anime in Drama
        self.assertFalse(self._keep(dict(good, vote_average=5.1)))            # badly rated
        self.assertFalse(self._keep({"first_air_date": "2026-01-01", "genre_ids": [18, 10764],
                                     "vote_count": 900, "vote_average": 8}, kind="tv"))  # reality

    def test_trending_first_then_recent_best(self):
        def fake_tmdb(path, **params):
            if path.startswith("/trending"):
                if params.get("page") != 1:
                    return {"results": []}
                return {"results": [
                    {"id": 1, "title": "Old", "release_date": "1999-01-01", "genre_ids": [18],
                     "vote_count": 9000, "vote_average": 8.8},
                    {"id": 2, "title": "Hot", "release_date": "2026-11-01", "genre_ids": [18],
                     "vote_count": 400, "vote_average": 7.2}]}
            self.assertIn("primary_release_date.gte", params)
            return {"total_pages": 1, "results": [
                {"id": 3, "title": "Recent", "release_date": "2025-03-01", "genre_ids": [18],
                 "vote_count": 3000, "vote_average": 8.1},
                {"id": 2, "title": "Hot", "release_date": "2026-11-01", "genre_ids": [18],
                 "vote_count": 400, "vote_average": 7.2}]}
        with patch.object(discover, "_tmdb", fake_tmdb), \
                patch.object(discover.datetime, "date", wraps=datetime.date) as d:
            d.today.return_value = self.TODAY
            out = discover.tmdb_candidates("movie", 18, "new")
        self.assertEqual([c["title"] for c in out], ["Hot", "Recent"])
        self.assertTrue(out[0]["trending"])
        self.assertFalse(out[1]["trending"])

    def test_callback_mode_defaults_to_new(self):
        self.assertEqual(discover._mode("ds:g:movie:18".split(":"), 4), "new")
        self.assertEqual(discover._mode("ds:g:movie:18:best".split(":"), 4), "best")


if __name__ == "__main__":
    unittest.main()
