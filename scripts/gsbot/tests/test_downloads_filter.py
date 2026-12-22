import unittest
from unittest.mock import Mock, patch

import downloads_filter as df
import torrent2


def T(h, state, progress=0.0, category="", tags="", **kw):
    return dict(hash=h * 40, name=f"t-{h}", state=state, progress=progress,
                category=category, tags=tags, **kw)


ITEMS = [
    T("a", "downloading", 0.4, "tg_bot", added_on=3, dlspeed=500),
    T("b", "uploading", 1.0, "tg_bot", "tg-bot, hd", added_on=2, upspeed=900, ratio=1.5),
    T("c", "stalledUP", 1.0, "manual", "seedbox", added_on=1, ratio=0.2),
    T("d", "queuedDL", 0.0, "sonarr", "tg-bot", added_on=4),
    T("e", "stoppedDL", 0.1, "", "", added_on=5),
    T("f", "forcedUP", 1.0, "", "", added_on=6),
    T("g", "error", 0.2, "", "", added_on=7),
]


@patch.object(torrent2, "QBIT_CATEGORY", "tg_bot")
@patch.object(torrent2, "QBIT_TAG", "tg-bot")
class FilterTests(unittest.TestCase):
    def names(self, f):
        # Most legacy behavior tests exercise status/source/tag filters independently.
        return [t["name"] for t in df.apply_filter(ITEMS, dict(df.DEFAULT_FILTER, cats=None, **f))]

    def test_bot_source_uses_category_or_tag(self):
        self.assertEqual(sorted(self.names({"src": "bot"})), ["t-a", "t-b", "t-d"])
        self.assertEqual(sorted(self.names({"src": "other"})), ["t-c", "t-e", "t-f", "t-g"])

    def test_status_groups(self):
        self.assertEqual(sorted(self.names({"st": "seed"})), ["t-b", "t-c", "t-f"])
        self.assertEqual(self.names({"st": "dl"}), ["t-a"])
        self.assertEqual(self.names({"st": "queue"}), ["t-d"])
        self.assertEqual(self.names({"st": "paused"}), ["t-e"])
        self.assertEqual(self.names({"st": "forced"}), ["t-f"])
        self.assertEqual(self.names({"st": "err"}), ["t-g"])

    def test_metadata_fetch_is_downloading_not_stalled(self):
        meta = T("m", "metaDL")
        self.assertTrue(df.matches_status(meta, "dl"))
        self.assertFalse(df.matches_status(meta, "stall"))
        self.assertTrue(df.matches_status(T("s", "stalledDL"), "stall"))
        self.assertEqual(sorted(self.names({"st": "done"})), ["t-b", "t-c", "t-f"])

    def test_default_categories_focus_media_sources(self):
        self.assertEqual(df.DEFAULT_FILTER["cats"], ["tg-bot", "radarr", "tv-sonarr"])
        items = [
            T("a", "downloading", 0.2, "tg_bot"),
            T("b", "downloading", 0.2, "radarr"),
            T("c", "downloading", 0.2, "tv-sonarr"),
            T("d", "downloading", 0.2, "manual"),
        ]
        self.assertEqual(sorted(t["hash"][0] for t in df.apply_filter(items, df.DEFAULT_FILTER)),
                         ["a", "b", "c"])
        self.assertEqual(len(df.apply_filter(items, dict(df.DEFAULT_FILTER, cats=None))), 4)
        self.assertEqual(df.apply_filter(items, dict(df.DEFAULT_FILTER, cats=[])), [])

    def test_status_badges_and_category_tags_are_readable(self):
        self.assertIn("DOWNLOADING", df.status_badge(ITEMS[0]))
        self.assertIn("QUEUED", df.status_badge(ITEMS[3]))
        self.assertIn("SEEDING", df.status_badge(ITEMS[1]))
        badges = df._badges(ITEMS[1])
        self.assertIn("tg-bot", badges)
        self.assertIn("hd", badges)

    def test_tag_filters(self):
        self.assertEqual(self.names({"tag": "hd"}), ["t-b"])
        self.assertEqual(sorted(self.names({"tag": df._UNTAGGED})), ["t-a", "t-e", "t-f", "t-g"])
        self.assertEqual(df.tag_counts(ITEMS)[0], ("tg-bot", 2))

    def test_sorting(self):
        self.assertEqual(self.names({"so": "new"})[0], "t-g")
        self.assertEqual(self.names({"so": "speed"})[:2], ["t-b", "t-a"])
        self.assertEqual(self.names({"st": "seed", "so": "ratio"})[0], "t-b")

    def test_counts_keep_source_filter(self):
        c = df.status_counts(ITEMS, dict(df.DEFAULT_FILTER, src="bot"))
        self.assertEqual((c["all"], c["seed"], c["queue"]), (3, 1, 1))

    def test_render_fits_telegram(self):
        for st, _ in df.STATUS:
            f = dict(df.DEFAULT_FILTER, st=st)
            text, chunk, page, total = df.render_browse(ITEMS * 3, f, 0)
            self.assertLessEqual(len(text), 4096)
            kb = df.browse_keyboard(f, chunk, df.apply_filter(ITEMS * 3, f), page, total)
            for row in kb.inline_keyboard:
                for b in row:
                    self.assertLessEqual(len(b.callback_data.encode()), 64)
        for t in ITEMS:
            self.assertIn(t["name"], df.render_item(t))
            df.item_keyboard(t)

    def test_seeding_shows_total_sent_not_speed(self):
        seeds = [T("s", "uploading", 1.0, "", "", upspeed=900, uploaded=3 * 1024 ** 3, ratio=0.5),
                 T("u", "stalledUP", 1.0, "", "", upspeed=0, uploaded=1024 ** 3, ratio=0.1)]
        text, *_ = df.render_browse(seeds, dict(df.DEFAULT_FILTER, st="seed", cats=None), 0)
        self.assertIn("4.0 GB</b> sent", text)
        self.assertIn("3.0 GB sent", text)
        self.assertNotIn("/s", text)

    def test_item_buttons_follow_state(self):
        labels = lambda t: [b.text for row in df.item_keyboard(t).inline_keyboard for b in row]
        self.assertIn("🚫 Stop forcing", labels(ITEMS[5]))
        self.assertIn("▶️ Resume", labels(ITEMS[4]))
        self.assertIn("⚡ Force start", labels(ITEMS[0]))


class ActionTests(unittest.TestCase):
    def test_v4_fallback_and_force_start(self):
        qb = Mock()

        def call(path, form):
            if path == "/api/v2/torrents/start":
                raise torrent2.QbitError(f"{path} failed (HTTP 404): Not Found")
        qb._call.side_effect = call
        with patch.object(torrent2, "_get_qbit", return_value=qb):
            df.run_action(["x" * 40], "fs")
        paths = [c.args[0] for c in qb._call.call_args_list]
        self.assertEqual(paths, ["/api/v2/torrents/start", "/api/v2/torrents/resume",
                                 "/api/v2/torrents/setForceStart"])
        self.assertEqual(qb._call.call_args_list[-1].args[1]["value"], "true")

    def test_other_errors_are_raised(self):
        qb = Mock()
        qb._call.side_effect = torrent2.QbitError("x failed (HTTP 403)")
        with patch.object(torrent2, "_get_qbit", return_value=qb):
            with self.assertRaises(torrent2.QbitError):
                df.run_action(["x" * 40], "pz")


if __name__ == "__main__":
    unittest.main()
