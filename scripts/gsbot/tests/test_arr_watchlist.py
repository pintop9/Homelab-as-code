import os
import tempfile
import unittest
from unittest.mock import patch

import arr_watchlist as aw


class HelperTests(unittest.TestCase):
    def test_set_fields_only_known_names(self):
        obj = {"fields": [{"name": "host", "value": ""}, {"name": "port", "value": 0}]}
        aw.set_fields(obj, {"host": "gluetun", "port": 8080, "nope": 1})
        self.assertEqual([f["value"] for f in obj["fields"]], ["gluetun", 8080])

    def test_pick_profile(self):
        ps = [{"id": 1, "name": "Any"}, {"id": 4, "name": "HD-1080p"}, {"id": 5, "name": "Ultra-HD"}]
        self.assertEqual(aw.pick_profile(ps)["id"], 4)
        self.assertEqual(aw.pick_profile(ps, "ultra-hd")["id"], 5)
        self.assertEqual(aw.pick_profile([{"id": 2, "name": "SD"}])["id"], 2)

    def test_pick_schema(self):
        self.assertEqual(aw.pick_schema([{"implementation": "Torznab"}], "Torznab"), {"implementation": "Torznab"})
        with self.assertRaises(aw.ArrError):
            aw.pick_schema([], "PlexImport")

    def test_new_items_first_look_is_baseline(self):
        items = [{"id": 1, "title": "A"}, {"id": 2, "title": "B"}]
        fresh, ids = aw.new_items("radarr", items, None)
        self.assertEqual((fresh, ids), ([], [1, 2]))
        fresh, ids = aw.new_items("radarr", items + [{"id": 3, "title": "C"}], ids)
        self.assertEqual([i["title"] for i in fresh], ["C"])

    def test_api_key_from_config_xml(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "radarr", "config"))
            with open(os.path.join(d, "radarr", "config", "config.xml"), "w") as f:
                f.write("<Config><ApiKey>abc123</ApiKey></Config>")
            with patch.object(aw, "APPDATA", d), patch.dict(os.environ, {"RADARR_API_KEY": ""}):
                self.assertEqual(aw.api_key("radarr"), "abc123")
                self.assertEqual(aw.api_key("sonarr"), "")


class ClientProblemTests(unittest.TestCase):
    QB = {"name": "qBittorrent", "protocol": "torrent", "enable": True, "tags": []}

    def test_untagged_client_is_fine(self):
        self.assertEqual(aw.client_problem([self.QB]), "")

    def test_every_client_tagged_is_the_radarr_error(self):
        tagged = dict(self.QB, tags=[3])
        msg = aw.client_problem([tagged], lambda: [{"id": 3, "label": "4k"}])
        self.assertTrue(msg.startswith("❌"))
        self.assertIn("qBittorrent (tag: 4k)", msg)
        self.assertIn("clear Tags", msg)

    def test_one_untagged_client_is_enough(self):
        self.assertEqual(aw.client_problem([dict(self.QB, tags=[3]), dict(self.QB, name="qb2")]), "")

    def test_disabled_tagless_client_does_not_count(self):
        msg = aw.client_problem([dict(self.QB, tags=[3]), dict(self.QB, name="old", enable=False)],
                                lambda: [{"id": 3, "label": "4k"}])
        self.assertIn("every torrent download client has a tag", msg)

    def test_all_off(self):
        self.assertIn("turned off", aw.client_problem([dict(self.QB, enable=False)]))

    def test_usenet_only_or_none_is_left_to_setup(self):
        self.assertEqual(aw.client_problem([]), "")
        self.assertEqual(aw.client_problem([{"name": "sab", "protocol": "usenet", "enable": True, "tags": [1]}]), "")

    def test_tag_names_unreadable_still_reports(self):
        def boom():
            raise aw.ArrError("HTTP 500")
        self.assertIn("tag: 3", aw.client_problem([dict(self.QB, tags=[3])], boom))

    def test_setup_reports_it_and_adds_nothing(self):
        posts = []

        def fake(app, path, method="GET", body=None, timeout=30):
            if method == "POST":
                posts.append(path)
                return {}
            return {"/api/v3/rootfolder": [{"path": "/movies"}],
                    "/api/v3/downloadclient": [dict(self.QB, implementation="QBittorrent", tags=[7])],
                    "/api/v3/tag": [{"id": 7, "label": "anime"}],
                    "/api/v3/indexer": [{"fields": [{"name": "baseUrl", "value": "x"}]}],
                    "/api/v3/importlist": [{"implementation": "PlexImport"}]}[path]
        with patch.object(aw, "call", side_effect=fake), patch.object(aw, "PLEX_TOKEN", "t"):
            out = aw.setup_app("radarr", {})
        self.assertEqual(posts, [])                       # the tag is the owner's setting: not changed
        self.assertTrue(any("tag: anime" in x for x in out))


class SetupTests(unittest.TestCase):
    def test_adds_only_missing_pieces(self):
        posts = []
        schema_list = {"implementation": "PlexImport", "fields": [{"name": "accessToken"}]}

        def fake(app, path, method="GET", body=None, timeout=30):
            if method == "POST":
                posts.append((path, body))
                return {}
            return {"/api/v3/rootfolder": [{"path": "/movies"}],
                    "/api/v3/downloadclient": [{"implementation": "QBittorrent"}],
                    "/api/v3/indexer": [],
                    "/api/v3/indexer/schema": [{"implementation": "Torznab", "fields": [
                        {"name": "baseUrl"}, {"name": "apiPath"}, {"name": "apiKey"}]}],
                    "/api/v3/importlist": [],
                    "/api/v3/qualityprofile": [{"id": 4, "name": "HD-1080p"}],
                    "/api/v3/importlist/schema": [schema_list]}[path]

        with patch.object(aw, "call", side_effect=fake), patch.object(aw, "PLEX_TOKEN", "tok"):
            out = aw.setup_app("radarr", {"yts": "YTS"})
        paths = [p for p, _ in posts]
        self.assertEqual(paths, ["/api/v3/indexer", "/api/v3/importlist"])   # root + qBit already there
        lst = posts[1][1]
        self.assertEqual((lst["qualityProfileId"], lst["rootFolderPath"], lst["searchOnAdd"]), (4, "/movies", True))
        self.assertEqual(lst["fields"][0]["value"], "tok")
        self.assertTrue(posts[0][1]["fields"][0]["value"].endswith("/indexers/yts/results/torznab"))
        self.assertEqual(len(out), 2)

    def test_sync_uses_the_list_id(self):
        sent = []

        def fake(app, path, method="GET", body=None, timeout=30):
            if path == "/api/v3/importlist":
                return [{"id": 7, "implementation": "PlexImport"}]
            sent.append((app, body))
            return {}

        with patch.object(aw, "call", side_effect=fake):
            res = aw.sync_now()
        self.assertEqual(res, {"radarr": "", "sonarr": ""})
        self.assertEqual(sent[0][1], {"name": "ImportListSync", "definitionId": 7})


if __name__ == "__main__":
    unittest.main()
