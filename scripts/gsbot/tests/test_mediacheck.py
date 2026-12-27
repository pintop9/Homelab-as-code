"""🧩 /mediacheck (mediamounts.py): Plex AND Jellyfin are compared with the host, the scan button asks both,
and a container that stops between the look and the read is "not running", not a storage alarm."""
import asyncio
import unittest
from types import SimpleNamespace
from unittest import mock

import mediamounts as mm

HOSTS = [{"path": "/storage/movies", "pool": True, "fstype": "fuse.mergerfs", "options": "rw,allow_other",
          "dev": 50, "under_dev": 7}]
MOUNT = [{"Source": "/storage", "Destination": "/media", "Propagation": "rslave", "RW": False}]


def check(containers, dev=lambda c, p: (50, ""), listing=lambda c, p: (93, ""), running=lambda c: True):
    with mock.patch.object(mm, "host_paths", return_value=[dict(h) for h in HOSTS]), \
            mock.patch.object(mm, "_count", return_value=93), \
            mock.patch.object(mm, "_host_dev", side_effect=lambda p: 50 if p == "/storage/movies" else 7), \
            mock.patch.object(mm, "_containers", return_value=list(containers)), \
            mock.patch.object(mm, "inspect", side_effect=lambda c: (running(c), MOUNT, "")), \
            mock.patch.object(mm, "map_path", return_value=("/media/movies", MOUNT[0])), \
            mock.patch.object(mm, "_risky", return_value=""), \
            mock.patch.object(mm, "_ctr_dev", side_effect=dev), \
            mock.patch.object(mm, "_ctr_list", side_effect=listing):
        return mm.check_all()


class Defaults(unittest.TestCase):
    def test_plex_and_jellyfin_are_both_checked_by_default(self):
        self.assertEqual(mm.PLAYERS, ("plex", "jellyfin"))
        with mock.patch.dict(mm.os.environ, {}, clear=False):
            mm.os.environ.pop("MEDIA_CHECK_CONTAINERS", None)
            default = mm._env("MEDIA_CHECK_CONTAINERS", f"{mm.PLEX_CONTAINER},{mm.JELLYFIN_CONTAINER},{mm.QBIT_CONTAINER}")
        self.assertEqual(default.split(",")[:2], ["plex", "jellyfin"])

    def test_both_commands_are_registered_new_name_first(self):
        added = []
        app = SimpleNamespace(add_handler=added.append, job_queue=None)
        mm.register(app)
        cmds = [sorted(h.commands) for h in added if hasattr(h, "commands")]
        self.assertEqual(cmds, [["mediacheck", "plexcheck"]])


class Check(unittest.TestCase):
    def test_both_fine(self):
        rep = check(["plex", "jellyfin"])
        self.assertEqual(rep["problems"], [])
        text, kb = mm.render(rep)
        self.assertIn("Media ↔ storage check", text)
        self.assertIn("📺 plex", text)
        self.assertIn("📺 jellyfin", text)
        self.assertIn("Everything sees the same files as the host", text)

    def test_jellyfin_on_an_old_copy_of_the_pool_is_found_and_named(self):
        rep = check(["plex", "jellyfin"], dev=lambda c, p: (50 if c == "plex" else 99, ""))
        self.assertEqual([(p["container"], p["kind"]) for p in rep["problems"]], [("jellyfin", "mismatch")])
        text, kb = mm.render(rep)
        data = [b.callback_data for row in kb.inline_keyboard for b in row]
        self.assertIn("mm:r:jellyfin", data)
        self.assertNotIn("mm:r:plex", data)

    def test_stopped_between_the_look_and_the_read_is_not_an_alarm(self):
        gone = "Error response from daemon: container 990ae14c is not running"
        for dev, listing in ((lambda c, p: (None, gone) if c == "qbittorrent" else (50, ""), lambda c, p: (93, "")),
                             (lambda c, p: (50, ""), lambda c, p: (None, gone) if c == "qbittorrent" else (93, ""))):
            rep = check(["plex", "qbittorrent"], dev=dev, listing=listing)
            self.assertEqual(rep["problems"], [])
            entry = next(c for c in rep["containers"] if c["name"] == "qbittorrent")
            self.assertIs(entry["running"], False)
            self.assertIn("⏸ not running", mm.render(rep)[0])

    def test_a_real_read_error_is_still_a_problem(self):
        rep = check(["plex", "jellyfin"], listing=lambda c, p: (None, "Permission denied") if c == "jellyfin" else (93, ""))
        self.assertEqual([(p["container"], p["kind"]) for p in rep["problems"]], [("jellyfin", "unreadable")])


class Scan(unittest.TestCase):
    def test_scans_both_apps_that_have_a_key(self):
        with mock.patch.object(mm, "PLEX_TOKEN", "t"), mock.patch.object(mm, "JELLYFIN_KEY", "k"), \
                mock.patch.object(mm, "plex_scan", return_value=(True, "Movies, Shows")) as plex, \
                mock.patch.object(mm, "jellyfin_scan", return_value=(True, "all libraries")) as jf:
            note = mm.scan_note()
        self.assertEqual((plex.call_count, jf.call_count), (1, 1))
        self.assertIn("Plex scan started: Movies, Shows", note)
        self.assertIn("Jellyfin scan started: all libraries", note)

    def test_only_the_app_with_a_key_and_a_failure_is_said(self):
        with mock.patch.object(mm, "PLEX_TOKEN", ""), mock.patch.object(mm, "JELLYFIN_KEY", "k"), \
                mock.patch.object(mm, "plex_scan") as plex, \
                mock.patch.object(mm, "jellyfin_scan", return_value=(False, "HTTP Error 401")):
            note = mm.scan_note()
        plex.assert_not_called()
        self.assertEqual(note, "❌ Jellyfin scan: HTTP Error 401")

    def test_jellyfin_scan_call(self):
        seen = {}

        def fake_open(req, timeout=0):
            seen.update(url=req.full_url, method=req.get_method(), auth=req.get_header("Authorization"))
            return SimpleNamespace(read=lambda: b"")
        with mock.patch.object(mm, "JELLYFIN_KEY", "k"), mock.patch.object(mm, "JELLYFIN_URL", "http://jf:8096"), \
                mock.patch.object(mm.urllib.request, "urlopen", fake_open):
            self.assertEqual(mm.jellyfin_scan(), (True, "all libraries"))
        self.assertEqual(seen, {"url": "http://jf:8096/Library/Refresh", "method": "POST",
                                "auth": 'MediaBrowser Token="k"'})
        with mock.patch.object(mm, "JELLYFIN_KEY", ""):
            self.assertFalse(mm.jellyfin_scan()[0])


class Alert(unittest.TestCase):
    def test_the_alarm_names_the_container_that_is_out_of_sync(self):
        rep = check(["plex", "jellyfin"], dev=lambda c, p: (50 if c == "plex" else 99, ""))
        sent = []
        bot = SimpleNamespace(send_message=mock.AsyncMock(side_effect=lambda *a, **k: sent.append(a[1])))
        ctx = SimpleNamespace(application=SimpleNamespace(bot_data={"mm_sig": ""}), bot=bot)
        with mock.patch.object(mm, "check_all", return_value=rep), mock.patch.object(mm, "OWNER_ID", 1), \
                mock.patch.object(mm, "_hermes", None), mock.patch.object(mm, "_alert_log", None):
            asyncio.run(mm.watch_job(ctx))
        self.assertEqual(len(sent), 1)
        self.assertIn("jellyfin can't see part of /storage", sent[0])
        self.assertNotIn("Plex can't see", sent[0])


class OnlyOne(unittest.TestCase):
    """/mediacheck jellyfin, and the 📺 Only … buttons: one container alone."""

    def test_only_that_container_is_looked_at(self):
        with mock.patch.object(mm, "host_paths", return_value=[dict(h) for h in HOSTS]), \
                mock.patch.object(mm, "_count", return_value=93), \
                mock.patch.object(mm, "_host_dev", side_effect=lambda p: 50 if p == "/storage/movies" else 7), \
                mock.patch.object(mm, "_containers", return_value=["plex", "jellyfin"]), \
                mock.patch.object(mm, "inspect", side_effect=lambda c: (True, MOUNT, "")) as looked, \
                mock.patch.object(mm, "map_path", return_value=("/media/movies", MOUNT[0])), \
                mock.patch.object(mm, "_risky", return_value=""), \
                mock.patch.object(mm, "_ctr_dev", return_value=(50, "")), \
                mock.patch.object(mm, "_ctr_list", return_value=(93, "")):
            rep = mm.check_all("jellyfin")
            text, kb = mm.render(rep)
        self.assertEqual([c.args[0] for c in looked.call_args_list], ["jellyfin"])
        self.assertEqual([c["name"] for c in rep["containers"]], ["jellyfin"])
        self.assertIn("only <b>jellyfin</b>", text)
        self.assertNotIn("📺 plex</b>", text)
        data = [b.callback_data for row in kb.inline_keyboard for b in row]
        self.assertIn("mm:one:plex", data)             # switch to the other one
        self.assertNotIn("mm:one:jellyfin", data)      # not the one on screen
        self.assertIn("mm:chk", data)                  # back to all of them
        self.assertIn("🔍 Check all", [b.text for row in kb.inline_keyboard for b in row])

    def test_full_report_offers_each_one(self):
        with mock.patch.object(mm, "_containers", return_value=["plex", "jellyfin"]):
            rep = check(["plex", "jellyfin"])
            data = [b.callback_data for row in mm.render(rep)[1].inline_keyboard for b in row]
        self.assertIn("mm:one:plex", data)
        self.assertIn("mm:one:jellyfin", data)

    def test_names(self):
        with mock.patch.object(mm, "_containers", return_value=["plex", "jellyfin"]):
            self.assertEqual(mm.pick_container(""), "")
            self.assertEqual(mm.pick_container("both"), "")
            self.assertEqual(mm.pick_container(" Jellyfin "), "jellyfin")
            self.assertIsNone(mm.pick_container("emby"))

    def test_a_look_at_one_does_not_reset_what_the_background_check_remembers(self):
        q = SimpleNamespace(data="mm:one:jellyfin", answer=mock.AsyncMock(), edit_message_text=mock.AsyncMock(),
                            message=SimpleNamespace(reply_text=mock.AsyncMock()))
        bot_data = {"mm_sig": "plex:/storage/movies:mismatch"}
        ctx = SimpleNamespace(application=SimpleNamespace(bot_data=bot_data))
        rep = {"host": [], "containers": [], "problems": [], "ts": 0, "only": "jellyfin"}
        with mock.patch.object(mm, "_is_owner", return_value=True), \
                mock.patch.object(mm, "_containers", return_value=["plex", "jellyfin"]), \
                mock.patch.object(mm, "check_all", return_value=rep) as chk, \
                mock.patch.object(mm, "_edit", mock.AsyncMock()):
            asyncio.run(mm.on_callback(SimpleNamespace(callback_query=q, effective_user=None), ctx))
        chk.assert_called_once_with("jellyfin")
        self.assertEqual(bot_data["mm_sig"], "plex:/storage/movies:mismatch")


if __name__ == "__main__":
    unittest.main()
