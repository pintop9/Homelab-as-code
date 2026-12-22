"""⬇️ Downloads Running / Past: bot, Sonarr and Radarr shown together, 🔀 Sources picker."""
import asyncio
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import downloads_filter as df
import downloads_view as dv
import torrent2


def T(h, category="", tags="", progress=0.3, state="downloading", **kw):
    return dict(hash=h * 40, name=f"t-{h}", state=state, progress=progress,
                category=category, tags=tags, added_on=1, **kw)


ITEMS = [
    T("a", "tg_bot"),                       # bot, by category
    T("b", "", "tg-bot"),                   # bot, by tag
    T("c", "tv-sonarr"),
    T("d", "radarr", progress=1.0, state="uploading"),
    T("e", "Radarr4K"),                     # a renamed Radarr category still counts
    T("f", "manual"),
    T("g", ""),
]


def ctx():
    return SimpleNamespace(chat_data={}, bot=SimpleNamespace(),
                           application=SimpleNamespace(bot_data={}))


@patch.object(torrent2, "QBIT_CATEGORY", "tg_bot")
@patch.object(torrent2, "QBIT_TAG", "tg-bot")
class SourceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {"XDG_STATE_HOME": self.tmp.name})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def names(self, sources):
        return sorted(t["name"][-1] for t in df.filter_sources(ITEMS, sources))

    def test_source_of(self):
        self.assertEqual([df.source_of(t) for t in ITEMS],
                         ["bot", "bot", "sonarr", "radarr", "radarr", "other", "other"])

    def test_default_shows_bot_sonarr_and_radarr(self):
        self.assertEqual(self.names(None), list("abcde"))
        self.assertEqual(df.DEFAULT_VIEW_SOURCES, ["bot", "sonarr", "radarr"])

    def test_one_or_more_sources(self):
        self.assertEqual(self.names(["radarr"]), ["d", "e"])
        self.assertEqual(self.names(["sonarr", "radarr"]), ["c", "d", "e"])
        self.assertEqual(self.names(["other"]), ["f", "g"])
        self.assertEqual(self.names(["bogus"]), list("abcde"))   # unusable → default

    def test_fetch_uses_every_category_then_filters(self):
        with patch.object(dv, "_CATEGORY", None), \
                patch.object(torrent2, "qbit_downloads", return_value=ITEMS) as qd:
            got = dv.fetch_torrents(["radarr"])
        qd.assert_called_once_with(category="")
        self.assertEqual([t["name"] for t in got], ["t-d", "t-e"])

    def test_downloads_category_env_still_pins_the_view(self):
        with patch.object(dv, "_CATEGORY", "tg_bot"), \
                patch.object(torrent2, "qbit_downloads", return_value=ITEMS[:1]) as qd:
            dv.fetch_torrents(["radarr"])
            self.assertIsNone(dv._sources(ctx(), 1))
        qd.assert_called_once_with(category="tg_bot")

    def test_header_and_button_name_the_sources(self):
        with patch.object(dv, "_CATEGORY", None):
            running, past = dv.split_torrents(df.filter_sources(ITEMS))
            text = dv.render_running(running, past, live=False, sources=["bot", "sonarr", "radarr"])
            self.assertIn("🎬 Radarr", text.splitlines()[0])
            self.assertIn("t-c", text)
            past_text, _, _ = dv.render_past(running, past, 0, ["radarr"])
            self.assertIn("t-d", past_text)
            kb = dv.running_keyboard(False, 0, ["radarr"]).inline_keyboard
            labels = [b.text for row in kb for b in row]
            self.assertIn("🔀 Sources: Radarr ▾", labels)
            past_kb = dv.past_keyboard(0, 1, ["bot", "sonarr", "radarr"]).inline_keyboard
            self.assertIn("🔀 Sources: All ▾", [b.text for row in past_kb for b in row])
            self.assertNotIn("dv:vs:m:r", [b.callback_data for row in dv.running_keyboard(False).inline_keyboard
                                           for b in row])

    def test_toggle_keeps_at_least_one(self):
        self.assertEqual(dv.toggle_source(["bot", "sonarr", "radarr"], "sonarr"), ["bot", "radarr"])
        self.assertEqual(dv.toggle_source(["radarr"], "other"), ["radarr", "other"])
        self.assertIsNone(dv.toggle_source(["radarr"], "radarr"))

    def test_chooser_counts_and_callbacks_fit(self):
        text, kb = dv.render_sources(ITEMS, ["radarr"], "p")
        labels = [b.text for row in kb.inline_keyboard for b in row]
        self.assertIn("✅ 🎬 Radarr (2)", labels)
        self.assertIn("⬜ 🤖 Bot (2)", labels)
        self.assertIn("↺ Bot + Sonarr + Radarr", labels)
        for row in kb.inline_keyboard:
            for b in row:
                self.assertLessEqual(len(b.callback_data.encode()), 64)
        self.assertEqual(kb.inline_keyboard[-1][0].callback_data, "dv:past:0")

    def test_choice_is_saved_per_chat_and_survives_restart(self):
        c = ctx()
        self.assertEqual(df.view_sources(c, 7), ["bot", "sonarr", "radarr"])
        df.set_view_sources(c, 7, ["radarr"])
        self.assertEqual(df.view_sources(ctx(), 7), ["radarr"])     # fresh chat_data, read from disk
        self.assertEqual(df.view_sources(ctx(), 8), ["bot", "sonarr", "radarr"])

    def test_filter_reset_keeps_sources(self):
        c = ctx()
        df.set_view_sources(c, 7, ["sonarr"])
        q = SimpleNamespace(message=SimpleNamespace(chat_id=7, message_id=1))
        with patch.object(df, "show_browse", AsyncMock()):
            asyncio.run(df.set_filter(q, c, "rs", ""))
        self.assertEqual(df.view_sources(c, 7), ["sonarr"])

    def test_callback_only_and_toggle(self):
        c = ctx()
        q = SimpleNamespace(message=SimpleNamespace(chat_id=9, message_id=5))
        edits = []

        async def fake_edit(bot, chat_id, message_id, text, kb):
            edits.append(text)
            return True

        with patch.object(dv, "_CATEGORY", None), patch.object(dv, "_edit", fake_edit), \
                patch.object(torrent2, "qbit_downloads", return_value=ITEMS):
            asyncio.run(dv.handle_callback(q, c, "dv:vs:o:radarr:r"))
            self.assertEqual(df.view_sources(c, 9), ["radarr"])
            asyncio.run(dv.handle_callback(q, c, "dv:vs:t:radarr:r"))      # would empty it
            self.assertEqual(df.view_sources(c, 9), ["radarr"])
            self.assertIn("Keep at least one", edits[-1])
            asyncio.run(dv.handle_callback(q, c, "dv:vs:t:sonarr:r"))
            self.assertEqual(df.view_sources(c, 9), ["sonarr", "radarr"])
            asyncio.run(dv.handle_callback(q, c, "dv:vs:d:r"))
            self.assertEqual(df.view_sources(c, 9), ["bot", "sonarr", "radarr"])

    def test_move_leaves_arr_downloads_out(self):
        c = ctx()
        q = SimpleNamespace(message=SimpleNamespace(chat_id=9, message_id=5))
        with patch.object(dv, "_CATEGORY", None), patch.object(dv, "_edit", AsyncMock(return_value=True)), \
                patch.object(torrent2, "qbit_downloads", return_value=ITEMS):
            asyncio.run(dv.show_move(q, c))
        self.assertEqual(sorted(h[0] for h in c.chat_data["dv_move"]), ["a", "b"])


if __name__ == "__main__":
    unittest.main()
