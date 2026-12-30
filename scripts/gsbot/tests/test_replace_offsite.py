"""🔁 Replace slow: offsite box downloads are listed and replaced (issue #266)."""
import asyncio
import unittest
from types import SimpleNamespace
from unittest import mock

import downloads_view as dv
import torrent2 as t

H = "d" * 40
P = "e" * 40
SB = {"hash": H, "name": "Show.S01E02.1080p", "state": "downloading", "progress": 0.4, "dlspeed": 0,
      "eta": 8640000, "num_seeds": 1, "_where": "offsite"}
PI = {"hash": P, "name": "Movie.2010.1080p", "state": "downloading", "progress": 0.2, "dlspeed": 5000,
      "eta": 600, "num_seeds": 9}


def query():
    return SimpleNamespace(message=SimpleNamespace(chat_id=1, message_id=2), answer=mock.AsyncMock())


class ReplaceOffsite(unittest.TestCase):
    def setUp(self):
        t._offsite_hashes.add(H)

    def tearDown(self):
        t._offsite_hashes.discard(H)

    def test_list_includes_offsite_downloads(self):
        seen = {}

        async def edit(bot, chat, mid, text, kb):
            seen["text"] = text
        c = SimpleNamespace(chat_data={}, bot=SimpleNamespace())
        with mock.patch.object(dv, "_load", mock.AsyncMock(return_value=([dict(SB), dict(PI)], []))), \
                mock.patch.object(dv, "stop_live"), mock.patch.object(dv, "_edit", edit):
            asyncio.run(dv.show_replace(query(), c))
        self.assertNotIn("Nothing is downloading", seen["text"])
        self.assertIn("Show.S01E02.1080p", seen["text"])
        self.assertIn("☁️ offsite box", seen["text"])
        self.assertIn(H[:16], c.chat_data["dv_rpl"])
        # the stalled offsite box one is slowest, so it comes first
        self.assertLess(seen["text"].index("Show.S01E02"), seen["text"].index("Movie.2010"))

    def test_replacing_a_offsite_download_deletes_it_on_the_offsite(self):
        sb, pi = mock.Mock(), mock.Mock()
        sb.info.return_value = []
        bot = SimpleNamespace(send_message=mock.AsyncMock())
        entry = {"replace": {"hash": H, "name": SB["name"], "where": "offsite"}}
        trk = {"chat_id": 1, "items": [{"status": "ok", "hash": "f" * 40}]}
        with mock.patch.object(t, "_get_offsite_qbit", return_value=sb), \
                mock.patch.object(t, "_get_qbit", return_value=pi), \
                mock.patch.object(dv, "delete_completely") as cleanup, \
                mock.patch.object(dv.asyncio, "sleep", mock.AsyncMock()):
            asyncio.run(dv._after_replace_sent(SimpleNamespace(bot=bot), entry, trk))
        sb.delete.assert_called_once_with([H], True)
        pi.delete.assert_not_called()
        cleanup.assert_not_called()          # never clean up Pi paths for an offsite box torrent
        self.assertIn("Replaced", bot.send_message.call_args.args[1])

    def test_replacing_a_pi_download_still_cleans_up_on_the_pi(self):
        bot = SimpleNamespace(send_message=mock.AsyncMock())
        entry = {"replace": {"hash": P, "name": PI["name"], "where": ""}}
        trk = {"chat_id": 1, "items": [{"status": "ok", "hash": "f" * 40}]}
        with mock.patch.object(dv, "delete_completely", return_value={"left": []}) as cleanup:
            asyncio.run(dv._after_replace_sent(SimpleNamespace(bot=bot), entry, trk))
        cleanup.assert_called_once_with([P])
        self.assertIn("Replaced", bot.send_message.call_args.args[1])


if __name__ == "__main__":
    unittest.main()
