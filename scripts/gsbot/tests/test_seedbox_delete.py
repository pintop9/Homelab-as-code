"""⬇️ Downloads: seedbox torrents can be paused, resumed and deleted from the bot."""
import asyncio
import unittest
from types import SimpleNamespace
from unittest import mock

import downloads_filter as df
import downloads_view as dv
import torrent2 as t

H = "c" * 40
SB = {"hash": H, "name": "Show.S01.1080p", "state": "uploading", "progress": 1.0, "size": 10,
      "tracker": "https://tracker.privtracker.example/a/announce", "category": "pt-shows",
      "save_path": "/home/u/downloads", "_where": "seedbox", "_local_path": "/storage/shows/Show.S01.1080p"}


def ctx():
    return SimpleNamespace(chat_data={"dv_del": {H[:16]: dict(SB)}, "dv_del_page": 0},
                           bot=SimpleNamespace())


def query():
    return SimpleNamespace(message=SimpleNamespace(chat_id=1, message_id=2), answer=mock.AsyncMock())


class SeedboxDelete(unittest.TestCase):
    def setUp(self):
        t._seedbox_hashes.add(H)

    def tearDown(self):
        t._seedbox_hashes.discard(H)
        t._seedbox_list.update(ts=0.0, items=[], error="")

    def test_confirm_says_where_and_warns_about_seeding(self):
        seen = {}

        async def edit(bot, chat, mid, text, kb):
            seen["text"] = text
        with mock.patch.object(dv, "_edit", edit):
            asyncio.run(dv.confirm_delete_one(query(), ctx(), H[:16]))
        self.assertIn("On the seedbox", seen["text"])
        self.assertIn("copy on the Pi stays", seen["text"])
        self.assertIn("/storage/shows/Show.S01.1080p", seen["text"])
        self.assertIn("hit-and-run", seen["text"])

    def test_delete_with_files_goes_to_the_seedbox_only(self):
        sb, pi = mock.Mock(), mock.Mock()
        sb.info.return_value = []
        with mock.patch.object(t, "_get_seedbox_qbit", return_value=sb), \
                mock.patch.object(t, "_get_qbit", return_value=pi), \
                mock.patch.object(dv, "delete_completely") as cleanup, \
                mock.patch.object(dv, "show_delete", mock.AsyncMock()) as shown, \
                mock.patch.object(dv.asyncio, "sleep", mock.AsyncMock()):
            asyncio.run(dv.delete_one(query(), ctx(), H[:16], "f"))
        sb.delete.assert_called_once_with([H], True)
        pi.delete.assert_not_called()
        cleanup.assert_not_called()        # never clean up Pi paths for a seedbox torrent
        self.assertIn("from the seedbox", shown.call_args.kwargs["note"])

    def test_pause_goes_to_the_seedbox(self):
        sb, pi = mock.Mock(), mock.Mock()
        with mock.patch.object(t, "_get_seedbox_qbit", return_value=sb), \
                mock.patch.object(t, "_get_qbit", return_value=pi):
            df.run_action([H], "pz")
        sb._call.assert_called_once_with("/api/v2/torrents/stop", {"hashes": H})
        pi._call.assert_not_called()

    def test_delete_list_includes_seedbox(self):
        self.assertEqual(dv._delete_items([dict(SB)], []), [dict(SB)])


if __name__ == "__main__":
    unittest.main()
