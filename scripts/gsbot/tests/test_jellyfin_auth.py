"""Jellyfin 12 answers 401 to X-Emby-Token and ?api_key=: every call sends the Authorization header (issue #268)."""
import pathlib
import unittest
from unittest import mock

import ready_watch

ROOT = pathlib.Path(__file__).resolve().parents[3]


class JellyfinAuth(unittest.TestCase):
    def test_ready_watch_sends_authorization_header(self):
        seen = {}

        class R:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return b"{}"

        def urlopen(req, timeout=0):
            seen["auth"] = req.get_header("Authorization")
            seen["old"] = req.get_header("X-emby-token")
            return R()
        with mock.patch.object(ready_watch, "JELLYFIN_API_KEY", "k123"), \
                mock.patch.object(ready_watch, "JELLYFIN_URL", "http://jf"), \
                mock.patch.object(ready_watch.urllib.request, "urlopen", urlopen):
            ready_watch._jf_req("/Items")
        self.assertEqual(seen["auth"], 'MediaBrowser Token="k123"')
        self.assertIsNone(seen["old"])

    def test_no_code_uses_the_old_jellyfin_auth(self):
        old = [str(p.relative_to(ROOT)) for d in ("scripts/gsbot", "scripts/seedbox", "watchsync")
               for p in (ROOT / d).glob("*.py") if '"X-Emby-Token"' in p.read_text(errors="ignore")]
        self.assertEqual(old, [])


if __name__ == "__main__":
    unittest.main()
