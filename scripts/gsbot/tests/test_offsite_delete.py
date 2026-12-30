"""⬇️ Downloads: offsite box torrents can be paused, resumed and deleted from the bot."""
import asyncio
import unittest
from types import SimpleNamespace
from unittest import mock

import downloads_filter as df
import downloads_view as dv
import torrent2 as t

H = "c" * 40
SB = {"hash": H, "name": "Show.S01.1080p", "state": "uploading", "progress": 1.0, "size": 10,
      "tracker": "https://tracker.privindex.example/a/announce", "category": "px-shows",
      "save_path": "/home/u/downloads", "_where": "offsite", "_local_path": "/storage/shows/Show.S01.1080p"}


def ctx():
    return SimpleNamespace(chat_data={"dv_del": {H[:16]: dict(SB)}, "dv_del_page": 0},
                           bot=SimpleNamespace())


def query():
    return SimpleNamespace(message=SimpleNamespace(chat_id=1, message_id=2), answer=mock.AsyncMock())


class OffsiteDelete(unittest.TestCase):
    def setUp(self):
        t._offsite_hashes.add(H)

    def tearDown(self):
        t._offsite_hashes.discard(H)
        t._offsite_list.update(ts=0.0, items=[], error="")

    def test_confirm_says_where_and_warns_about_seeding(self):
        seen = {}

        async def edit(bot, chat, mid, text, kb):
            seen["text"] = text
        with mock.patch.object(dv, "_edit", edit):
            asyncio.run(dv.confirm_delete_one(query(), ctx(), H[:16]))
        self.assertIn("On the offsite box", seen["text"])
        self.assertIn("copy on the Pi stays", seen["text"])
        self.assertIn("/storage/shows/Show.S01.1080p", seen["text"])
        self.assertIn("hit-and-run", seen["text"])

    def test_delete_with_files_goes_to_the_offsite_only(self):
        sb, pi = mock.Mock(), mock.Mock()
        sb.info.return_value = []
        with mock.patch.object(t, "_get_offsite_qbit", return_value=sb), \
                mock.patch.object(t, "_get_qbit", return_value=pi), \
                mock.patch.object(dv, "delete_completely") as cleanup, \
                mock.patch.object(dv, "show_delete", mock.AsyncMock()) as shown, \
                mock.patch.object(dv.asyncio, "sleep", mock.AsyncMock()):
            asyncio.run(dv.delete_one(query(), ctx(), H[:16], "f"))
        sb.delete.assert_called_once_with([H], True)
        pi.delete.assert_not_called()
        cleanup.assert_not_called()        # never clean up Pi paths for an offsite box torrent
        self.assertIn("from the offsite box", shown.call_args.kwargs["note"])

    def test_offsite_silent_on_the_check_is_not_still_there(self):
        sb, pi = mock.Mock(), mock.Mock()
        sb.info.side_effect = t.QbitError("timed out")       # the check after the delete gets no answer
        offline_row = dict(SB, _sb_offline=True)
        with mock.patch.object(t, "_get_offsite_qbit", return_value=sb), \
                mock.patch.object(t, "_get_qbit", return_value=pi), \
                mock.patch.object(t, "_offsite_fallback_row", return_value=offline_row), \
                mock.patch.object(dv, "show_delete", mock.AsyncMock()) as shown, \
                mock.patch.object(dv.asyncio, "sleep", mock.AsyncMock()):
            asyncio.run(dv.delete_one(query(), ctx(), H[:16], "f"))
        sb.delete.assert_called_once_with([H], True)
        self.assertNotIn("still in qBittorrent", shown.call_args.kwargs["note"])
        self.assertIn("from the offsite box", shown.call_args.kwargs["note"])

    def test_pause_goes_to_the_offsite(self):
        sb, pi = mock.Mock(), mock.Mock()
        with mock.patch.object(t, "_get_offsite_qbit", return_value=sb), \
                mock.patch.object(t, "_get_qbit", return_value=pi):
            df.run_action([H], "pz")
        sb._call.assert_called_once_with("/api/v2/torrents/stop", {"hashes": H})
        pi._call.assert_not_called()

    def test_delete_list_includes_offsite(self):
        self.assertEqual(dv._delete_items([dict(SB)], []), [dict(SB)])


class OffsiteAndPiDelete(unittest.TestCase):
    """🗑 Offsite box + Pi: the offsite box's torrent + files, then the sync's copy on the Pi."""

    def setUp(self):
        import os
        import tempfile
        t._offsite_hashes.add(H)
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.join(self.tmp.name, ".offsite-tv-sonarr")
        self.copy = os.path.join(self.root, "Show.S01.1080p")
        os.makedirs(self.copy)
        open(os.path.join(self.copy, "e01.mkv"), "w").close()
        self.item = dict(SB, category="tv-sonarr", _local_path=self.copy)
        self.patches = [mock.patch.object(dv, "_offsite_dest_roots", return_value={self.root}),
                        mock.patch.object(t, "_synced", return_value={H: {"path": self.copy}})]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()
        t._offsite_hashes.discard(H)
        t._offsite_list.update(ts=0.0, items=[], error="")

    def ctx(self):
        return SimpleNamespace(chat_data={"dv_del": {H[:16]: dict(self.item)}, "dv_del_page": 0},
                               bot=SimpleNamespace())

    def screen(self, fn, *args):
        seen = {}

        async def edit(bot, chat, mid, text, kb):
            seen.update(text=text, buttons={b.text: b.callback_data for row in kb.inline_keyboard for b in row})
        with mock.patch.object(dv, "_edit", edit):
            asyncio.run(fn(query(), self.ctx(), *args))
        return seen

    def test_confirm_offers_offsite_only_or_both(self):
        seen = self.screen(dv.confirm_delete_one, H[:16])
        self.assertEqual(seen["buttons"]["☁️ Offsite box only"], f"dv:DEL:{H[:16]}:f")
        self.assertEqual(seen["buttons"]["🗑 Offsite box + Pi"], f"dv:DELB:{H[:16]}")
        self.assertNotIn("🗑 Delete + files", seen["buttons"])   # no duplicate button
        self.assertIn("Sonarr/Radarr", seen["text"])

    def test_both_asks_once_more(self):
        seen = self.screen(dv.confirm_delete_both, H[:16])
        self.assertIn("can't be undone", seen["text"])
        self.assertIn(self.copy, seen["text"])
        self.assertEqual(seen["buttons"]["🗑 Yes, delete both"], f"dv:DEL:{H[:16]}:b")

    def test_both_deletes_the_offsite_then_the_pi_copy(self):
        import os
        sb, pi = mock.Mock(), mock.Mock()
        sb.info.return_value = []
        with mock.patch.object(t, "_get_offsite_qbit", return_value=sb), \
                mock.patch.object(t, "_get_qbit", return_value=pi), \
                mock.patch.object(dv, "show_delete", mock.AsyncMock()) as shown, \
                mock.patch.object(dv.asyncio, "sleep", mock.AsyncMock()):
            asyncio.run(dv.delete_one(query(), self.ctx(), H[:16], "b"))
        sb.delete.assert_called_once_with([H], True)
        pi.delete.assert_not_called()
        self.assertFalse(os.path.exists(self.copy))
        self.assertTrue(os.path.isdir(self.root))          # never the sync's folder itself
        self.assertIn("the offsite box and the Pi", shown.call_args.kwargs["note"])

    def test_pi_copy_stays_when_the_offsite_delete_fails(self):
        import os
        sb = mock.Mock()
        sb.info.return_value = [{"hash": H}]
        with mock.patch.object(t, "_get_offsite_qbit", return_value=sb), \
                mock.patch.object(dv, "show_delete", mock.AsyncMock()) as shown, \
                mock.patch.object(dv.asyncio, "sleep", mock.AsyncMock()):
            asyncio.run(dv.delete_one(query(), self.ctx(), H[:16], "b"))
        self.assertTrue(os.path.exists(self.copy))
        self.assertIn("still in qBittorrent", shown.call_args.kwargs["note"])

    def test_only_inside_a_sync_folder(self):
        with mock.patch.object(dv, "_offsite_dest_roots", return_value={"/somewhere/else"}):
            path, why = dv.pi_copy_check(self.item)
        self.assertEqual(path, "")
        self.assertIn("OFFSITE_DEST", why)

    def test_kept_when_another_torrent_shares_the_copy(self):
        other = "d" * 40
        with mock.patch.object(t, "_synced", return_value={H: {"path": self.copy}, other: {"path": self.copy}}):
            path, why = dv.pi_copy_check(self.item)
        self.assertEqual(path, "")
        self.assertIn("another", why)

    def test_both_needs_a_offsite_torrent(self):
        item = dict(self.item, _where="pi")
        ctx = SimpleNamespace(chat_data={"dv_del": {H[:16]: item}, "dv_del_page": 0}, bot=SimpleNamespace())
        with mock.patch.object(dv, "show_delete", mock.AsyncMock()) as shown, \
                mock.patch.object(dv, "delete_pi_copy") as pi_del:
            asyncio.run(dv.delete_one(query(), ctx, H[:16], "b"))
        pi_del.assert_not_called()
        self.assertIn("out of date", shown.call_args.kwargs["note"])

    def test_real_dest_roots_come_from_the_sync_config(self):
        self.patches[0].stop()
        try:
            roots = dv._offsite_dest_roots()
        finally:
            self.patches[0].start()
        self.assertIn("/storage/shows/.offsite-tv-sonarr", roots)


if __name__ == "__main__":
    unittest.main()
