"""Public trackers first: /dl's 🔐 PrivTracker only button, followed shows that fall back to
PrivTracker only when no public release is found, and Sonarr indexer priorities."""
import asyncio
import unittest
from types import SimpleNamespace
from unittest import mock

import arr_watchlist as aw
import torrent2 as t
import watchlist as wl

PT = {"title": "Show.S01E01.1080p.WEB.H264", "size": 10, "seeders": 90, "peers": 3, "magnet": "",
      "link": "http://jackett/dl/privtracker/x", "tracker": "PrivTracker", "tracker_id": "privtracker",
      "private": True, "published": 0}
PUB = dict(PT, title="Show.S01E01.1080p.x265", seeders=12, tracker="1337x", tracker_id="1337x", private=False)
PUB4K = dict(PUB, title="Show.S01E01.2160p.x265", seeders=50)


def entry(results):
    return {"results": [dict(r) for r in results], "query": "show s01e01", "page": 0}


def buttons(kb):
    return [(b.text, b.callback_data) for row in kb.inline_keyboard for b in row]


class PrivTrackerOnly(unittest.TestCase):
    def test_button_only_when_the_list_mixes_trackers(self):
        _, kb = t._build_results_view("tg", entry([PT, PUB]))
        self.assertIn(("🔐 PrivTracker only (1)", "dl:S:tg:pt"), buttons(kb))
        for only in ([PT], [PUB]):
            _, kb = t._build_results_view("tg", entry(only))
            self.assertFalse([b for b in buttons(kb) if b[1].startswith("dl:S:")])

    def test_filter_shows_privtracker_and_can_go_back(self):
        e = entry([PUB, PT, PUB4K])
        e["src"] = "pt"
        self.assertEqual(t._view_order(e), [1])
        text, kb = t._build_results_view("tg", e)
        self.assertIn("PrivTracker only", text)
        self.assertNotIn("1337x", text)
        self.assertIn(("🌐 All trackers (3)", "dl:S:tg:all"), buttons(kb))

    def test_public_results_are_counted(self):
        with mock.patch.object(t, "seedbox_adds_on", return_value=True):
            text, _ = t._build_results_view("tg", entry([PT, PUB, PUB4K]))
        self.assertIn("🌐 <b>2</b> public", text)
        self.assertIn("removed from the seedbox", text)

    def test_tap_switches_the_view(self):
        e = entry([PT, PUB])
        edits = []

        async def safe_edit(q, text, **kw):
            edits.append(text)
        query = SimpleNamespace(data="dl:S:tg:pt", message=SimpleNamespace())
        upd = SimpleNamespace(callback_query=query, effective_user=SimpleNamespace(id=0))
        ctx = SimpleNamespace(user_data={t.PENDING_KEY: {"tg": e}}, bot=SimpleNamespace())

        async def nothing(q):
            return None
        with mock.patch.object(t, "_safe_edit", safe_edit), mock.patch.object(t, "_safe_answer", nothing):
            asyncio.run(t.on_dl_callback(upd, ctx))
            self.assertEqual(e["src"], "pt")
            query.data = "dl:S:tg:all"
            asyncio.run(t.on_dl_callback(upd, ctx))
        self.assertEqual(e["src"], "")
        self.assertEqual(len(edits), 2)


class FollowedShows(unittest.TestCase):
    def test_public_first_then_privtracker(self):
        got = wl.rank_for_follow([PT, PUB4K, PUB], "1080p")
        self.assertEqual([r["tracker"] for r in got], ["1337x", "PrivTracker", "1337x"])
        self.assertEqual(got[0]["title"], PUB["title"])
        self.assertEqual(wl.rank_for_follow([PT, PUB4K], "1080p")[0]["tracker"], "PrivTracker")

    def test_any_quality_still_public_first(self):
        self.assertEqual(wl.rank_for_follow([PT, PUB], "any")[0]["tracker"], "1337x")

    def test_off_is_just_seeders(self):
        with mock.patch.object(wl, "PREFER_PUBLIC", False):
            self.assertEqual(wl.rank_for_follow([PUB, PT], "1080p")[0]["tracker"], "PrivTracker")


def ix(iid, prio=25, ix_id=1):
    url = f"http://gluetun:9117/api/v2.0/indexers/{iid}/results/torznab/"
    return {"id": ix_id, "name": iid, "priority": prio, "fields": [{"name": "baseUrl", "value": url}]}


class SonarrPriorities(unittest.TestCase):
    def test_apps(self):
        self.assertEqual(aw.prefer_public_apps("sonarr"), ["sonarr"])
        self.assertEqual(aw.prefer_public_apps("sonarr, radarr"), ["sonarr", "radarr"])
        self.assertEqual(aw.prefer_public_apps("off"), [])
        self.assertEqual(aw.prefer_public_apps(aw.PREFER_PUBLIC_RAW), ["sonarr", "radarr"])

    def test_wanted_priority(self):
        self.assertEqual(aw.wanted_priority(ix("privtracker"), set()), aw.PRIVATE_PRIORITY)
        self.assertEqual(aw.wanted_priority(ix("iptorrents"), {"iptorrents"}), aw.PRIVATE_PRIORITY)
        self.assertEqual(aw.wanted_priority(ix("1337x"), set()), aw.PUBLIC_PRIORITY)
        self.assertIsNone(aw.wanted_priority(ix("all"), set()))          # mixes both kinds
        self.assertIsNone(aw.wanted_priority({"fields": [{"name": "baseUrl", "value": "https://x"}]}, set()))
        self.assertLess(aw.PUBLIC_PRIORITY, aw.PRIVATE_PRIORITY)

    def test_only_changes_what_differs(self):
        calls = []

        def call(app, path, method="GET", body=None, timeout=30):
            calls.append((method, path, body and body.get("priority")))
            if method == "GET":
                return [ix("privtracker", 25, 1), ix("1337x", aw.PUBLIC_PRIORITY, 2), ix("all", 25, 3)]
        with mock.patch.object(aw, "call", call), \
                mock.patch.object(t, "refresh_configured_indexers", return_value={"privtracker", "1337x"}):
            changed = aw.prefer_public("sonarr")
        self.assertEqual(changed, [f"privtracker: 25 → {aw.PRIVATE_PRIORITY}"])
        self.assertEqual(calls[1], ("PUT", "/api/v3/indexer/1?forceSave=true", aw.PRIVATE_PRIORITY))
        self.assertEqual(len(calls), 2)

    def test_jackett_down_changes_nothing(self):
        with mock.patch.object(t, "refresh_configured_indexers", return_value=None), \
                mock.patch.object(aw, "call") as call:
            with self.assertRaises(aw.ArrError):
                aw.prefer_public("sonarr")
        call.assert_not_called()


if __name__ == "__main__":
    unittest.main()
