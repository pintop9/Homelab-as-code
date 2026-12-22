"""/keys (keys_view.py) and /apilogs (api_log.py): no secret value may ever reach the output."""
import json
import os
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

import api_log
import keys_view

SECRET = "sk-ant-api03-SUPERSECRETVALUE1234567890abcdef"
PLEX = "plexTOKEN9x8y7z6w5v4u"


class Inventory(unittest.TestCase):
    def test_inventory_is_valid_and_has_no_values(self):
        items = keys_view.inventory()
        self.assertGreater(len(items), 20)
        ids = [e["id"] for e in items]
        self.assertEqual(len(ids), len(set(ids)), "duplicate ids")
        for e in items:
            self.assertIn(e.get("host"), keys_view.HOST_TITLES, e["id"])
            self.assertTrue(e.get("where"), e["id"])
        with open(keys_view.INVENTORY, encoding="utf-8") as fh:
            raw = fh.read()
        for bad in ("sk-ant-", "ghp_", "github_pat_", "BEGIN OPENSSH", "xoxb-"):
            self.assertNotIn(bad, raw)

    def test_every_env_example_secret_is_in_the_inventory(self):
        """A new *_KEY / *_TOKEN / *_PASS line in a template must be added to the inventory too."""
        known = {(e["where"]["env"]["file"], e["where"]["env"]["var"])
                 for e in keys_view.inventory() if "env" in e["where"]}
        for f in sorted({f for f, _ in known}):
            example = keys_view._path(f + ".example")
            if not os.path.exists(example):
                continue
            for var in keys_view.parse_env_file(example):
                if keys_view.SECRET_NAME.search(var):
                    self.assertIn((f, var), known, f"{var} in {f}.example isn't in keys_inventory.json")


class Checks(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.env = os.path.join(d, "x.env")
        with open(self.env, "w") as fh:
            fh.write(f"MY_API_KEY={SECRET}\nEMPTY_TOKEN=\nOTHER_TOKEN='{PLEX}'\n")
        os.chmod(self.env, 0o644)
        self.st = {"salt": "ab" * 32, "seen": {}}

    def tearDown(self):
        self.tmp.cleanup()

    def entry(self, **kw):
        e = {"id": "k", "name": "K", "host": "pi", "where": {"env": {"file": self.env, "var": "MY_API_KEY"}}}
        e.update(kw)
        return e

    def test_set_key_shows_fingerprint_not_value(self):
        r = keys_view.check(self.entry(), self.st, {}, now=1_000_000)
        text = json.dumps(r)
        self.assertNotIn(SECRET, text)
        self.assertNotIn(SECRET[-4:], text)
        self.assertEqual(r["fp"], keys_view.fingerprint(SECRET, self.st["salt"]))
        self.assertEqual(r["level"], "warn")               # 0644 file
        self.assertTrue(any("chmod 600" in f for f in r["facts"]))

    def test_rotation_change_and_expiry(self):
        os.chmod(self.env, 0o600)
        e = self.entry(rotate_days=30)
        keys_view.check(e, self.st, {}, now=0 + 86400)
        r = keys_view.check(e, self.st, {}, now=86400 * 40)
        self.assertEqual(r["level"], "warn")
        self.assertTrue(any("rotate due" in f for f in r["facts"]))
        with open(self.env, "a") as fh:
            fh.write("MY_API_KEY=new-value-xyz\n")
        r = keys_view.check(e, self.st, {}, now=86400 * 41)
        self.assertEqual(r["level"], "ok")
        self.assertEqual(r["changed"], 86400 * 41)
        r = keys_view.check(e, self.st, {"k": {"expires": "1970-01-01"}}, now=86400 * 42)
        self.assertEqual(r["level"], "bad")

    def test_missing_optional_and_elsewhere(self):
        e = self.entry(where={"env": {"file": self.env, "var": "EMPTY_TOKEN"}})
        self.assertEqual(keys_view.check(e, self.st, {})["level"], "bad")
        e["optional"] = True
        self.assertEqual(keys_view.check(e, self.st, {})["level"], "off")
        e2 = self.entry(host="pc", where={"env": {"file": "/nope/x.env", "var": "A"}})
        self.assertEqual(keys_view.check(e2, self.st, {}, host="pi")["level"], "away")

    def test_unlisted_and_ssh_parse(self):
        items = [self.entry()]
        with patch("glob.glob", return_value=[]):
            out = keys_view.unlisted(items)
        self.assertIn(f"OTHER_TOKEN in {self.env}", out)
        self.assertFalse(any("EMPTY_TOKEN" in x or "MY_API_KEY" in x for x in out))
        i = keys_view.parse_ssh_fp("256 SHA256:abcDEF+/1 pi@raspberrypi (ED25519)")
        self.assertEqual((i["bits"], i["fp"], i["comment"], i["type"]),
                         (256, "SHA256:abcDEF+/1", "pi@raspberrypi", "ED25519"))

    def test_overview_never_contains_values(self):
        e = self.entry()
        with patch.object(keys_view, "inventory", return_value=[e]), \
             patch.object(keys_view, "STATE", os.path.join(self.tmp.name, "s.json")), \
             patch.object(keys_view, "LOCAL", os.path.join(self.tmp.name, "l.json")), \
             patch.object(keys_view, "authorized_keys", return_value=[]), \
             patch("glob.glob", return_value=[]):
            text = keys_view.overview() + keys_view.detail("k")
        self.assertNotIn(SECRET, text)
        self.assertNotIn(PLEX, text)
        self.assertIn("fp ", text)

    def test_state_files_are_owner_only(self):
        p = os.path.join(self.tmp.name, "s.json")
        keys_view._write_json(p, {"salt": "00"})
        self.assertEqual(os.stat(p).st_mode & 0o777, 0o600)

    def test_set_expiry(self):
        with patch.object(keys_view, "LOCAL", os.path.join(self.tmp.name, "l.json")):
            self.assertIn("expires 2030-01-02", keys_view.set_expiry("telegram", "2030-01-02"))
            self.assertIn("YYYY-MM-DD", keys_view.set_expiry("telegram", "soon"))
            self.assertIn("No key", keys_view.set_expiry("nope", "2030-01-02"))


class ApiLog(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = [patch.object(api_log, "LOG_FILE", os.path.join(self.tmp.name, "log.json")),
                  patch.dict(os.environ, {"PLEX_TOKEN": PLEX, "ANTHROPIC_API_KEY": SECRET,
                                          "PLEX_URL": "http://10.0.0.5:32400"})]
        for p in self.p:
            p.start()
        api_log._STATE.clear()

    def tearDown(self):
        for p in self.p:
            p.stop()
        api_log._STATE.clear()
        self.tmp.cleanup()

    def test_service_detection(self):
        self.assertEqual(api_log.service_of("http://10.0.0.5:32400/status/sessions"), "plex")
        self.assertEqual(api_log.service_of("http://127.0.0.1:9117/api/v2.0/indexers/all/results"), "jackett")
        self.assertEqual(api_log.service_of("https://api.themoviedb.org/3/search/movie"), "tmdb")
        self.assertEqual(api_log.service_of("https://example.org/x"), "example.org")

    def test_scrubbing(self):
        host, path = api_log.safe_url(f"http://u:pw@10.0.0.5:32400/library/{PLEX}/x?X-Plex-Token={PLEX}")
        self.assertEqual(host, "10.0.0.5:32400")
        self.assertNotIn(PLEX, path)
        self.assertNotIn("pw", host)
        self.assertEqual(api_log.scrub("https://api.telegram.org/bot123:AAH-abc_def/getMe"),
                         "https://api.telegram.org/bot***/getMe")
        self.assertNotIn(SECRET, api_log.scrub(f"error: bad key {SECRET}"))
        self.assertIn("apikey=***", api_log.scrub("x?apikey=abc123&q=dune"))

    def test_record_summary_and_file(self):
        api_log.record(f"http://10.0.0.5:32400/library/sections?X-Plex-Token={PLEX}", "GET", 200, 40)
        api_log.record("http://127.0.0.1:9117/api/v2.0/indexers/x/results?apikey=zzz", "GET", None, 20000,
                       f"URLError: timed out {SECRET}")
        api_log.flush(force=True)
        with open(api_log.LOG_FILE) as fh:
            raw = fh.read()
        self.assertNotIn(PLEX, raw)
        self.assertNotIn(SECRET, raw)
        self.assertNotIn("zzz", raw)
        text = api_log.summary_text() + api_log.errors_text() + api_log.recent_text("plex")
        self.assertIn("Plex", text)
        self.assertIn("Jackett", text)
        self.assertIn("failing since", text)
        self.assertNotIn(PLEX, text)

    def test_install_wraps_urllib(self):
        calls = []
        with patch.object(api_log, "record", side_effect=lambda *a, **k: calls.append(a)), \
             patch.object(api_log, "_INSTALLED", False), \
             patch.object(urllib.request.OpenerDirector, "open", autospec=True) as fake:
            fake.side_effect = urllib.error.HTTPError("http://127.0.0.1:8080/api/v2/auth/login", 403,
                                                      "Forbidden", {}, None)
            api_log.install()
            try:
                with self.assertRaises(urllib.error.HTTPError):
                    urllib.request.urlopen(urllib.request.Request("http://127.0.0.1:8080/api/v2/auth/login",
                                                                  data=b"x"))
            finally:
                urllib.request.OpenerDirector.open = fake
        self.assertEqual(calls[0][1:3], ("POST", 403))


if __name__ == "__main__":
    unittest.main()
