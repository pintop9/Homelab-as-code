"""Tests for scripts/offsite/offsite_sync.py: Sonarr/Radarr import after a copy, and clean-up
of grabs they moved away (no offsite box, Sonarr or Radarr needed: a local fake HTTP server)."""
import importlib.util
import json
import os
import tempfile
import threading
import time
import unittest
import unittest.mock
from http.server import BaseHTTPRequestHandler, HTTPServer

from ci_ports import local_server

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("offsite_sync",
                                              os.path.join(HERE, "..", "offsite", "offsite_sync.py"))
sb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sb)


class FakeArr(BaseHTTPRequestHandler):
    calls: list = []

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        FakeArr.calls.append((self.path, self.headers.get("X-Api-Key"), body))
        self.send_response(201)
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *a):
        pass


class ArrImport(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.srv = local_server(HTTPServer, FakeArr)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        FakeArr.calls = []
        bot = os.path.join(self.tmp, "bot.env")
        with open(bot, "w") as fh:
            fh.write(f"SONARR_URL=http://127.0.0.1:{self.srv.server_port}\nSONARR_API_KEY=k1\n")
        self._bot, sb.BOT_ENV = sb.BOT_ENV, bot
        env = os.path.join(self.tmp, "offsite.env")
        with open(env, "w") as fh:
            fh.write(f"OFFSITE_QBIT_URL=x\nOFFSITE_ARR_APPDATA={self.tmp}/appdata\n")
        self.cfg = sb.Config(env)

    def tearDown(self):
        sb.BOT_ENV = self._bot
        self.srv.shutdown()

    def test_defaults_route_arr_categories_to_staging(self):
        # inside the libraries Sonarr/Radarr import into, so their import is a rename
        self.assertEqual(self.cfg.dest["tv-sonarr"], "/storage/shows/.offsite-tv-sonarr")
        self.assertEqual(self.cfg.dest["radarr"], "/storage/movies/.offsite-radarr")
        self.assertEqual(self.cfg.dest["sb-shows"], "/storage/shows")
        self.assertEqual(self.cfg.arr, {"tv-sonarr": "sonarr", "radarr": "radarr"})

    def test_path_is_translated_for_the_container(self):
        # the library mounts (/shows, /movies), the same mount their root folders are on
        self.assertEqual(sb.arr_path(self.cfg, "/storage/shows/.offsite-tv-sonarr/A"),
                         "/shows/.offsite-tv-sonarr/A")
        self.assertEqual(sb.arr_path(self.cfg, "/storage/movies/.offsite-radarr/M"),
                         "/movies/.offsite-radarr/M")
        # older setups that still stage in /mnt/HDD/downloads keep working
        self.assertEqual(sb.arr_path(self.cfg, "/mnt/HDD/downloads/offsite/tv-sonarr/A"),
                         "/downloads/offsite/tv-sonarr/A")
        self.assertEqual(sb.arr_path(self.cfg, "/storage/showsX/A"), "/storage/showsX/A")
        self.assertEqual(sb.arr_path(self.cfg, "/elsewhere/A"), "/elsewhere/A")

    def test_an_old_single_pair_map_still_gets_the_library_mounts(self):
        # offsite.env files made from the old template set only /mnt/HDD/downloads:/downloads
        env = os.path.join(self.tmp, "old.env")
        with open(env, "w") as fh:
            fh.write("OFFSITE_QBIT_URL=x\nOFFSITE_ARR_PATH_MAP=/mnt/HDD/downloads:/downloads\n")
        cfg = sb.Config(env)
        self.assertEqual(sb.arr_path(cfg, "/storage/shows/.offsite-tv-sonarr/A"), "/shows/.offsite-tv-sonarr/A")
        self.assertEqual(sb.arr_path(cfg, "/mnt/HDD/downloads/x"), "/downloads/x")

    def test_a_pair_you_set_wins_and_the_longest_match_is_used(self):
        env = os.path.join(self.tmp, "mine.env")
        with open(env, "w") as fh:
            fh.write("OFFSITE_QBIT_URL=x\nOFFSITE_ARR_PATH_MAP=/storage/shows:/tv, /storage/shows/.x:/stage/\n")
        cfg = sb.Config(env)
        self.assertEqual(sb.arr_path(cfg, "/storage/shows/A"), "/tv/A")
        self.assertEqual(sb.arr_path(cfg, "/storage/shows/.x/A"), "/stage/A")
        self.assertEqual(sb.arr_path(cfg, "/storage/movies/M"), "/movies/M")

    def test_sonarr_is_asked_to_import_with_the_hash(self):
        note = sb.arr_import(self.cfg, {"hash": "abc1", "category": "tv-sonarr"},
                             "/storage/shows/.offsite-tv-sonarr/Show.S01E01")
        self.assertEqual(note, "Sonarr importing")
        path, key, body = FakeArr.calls[-1]
        self.assertEqual((path, key), ("/api/v3/command", "k1"))
        self.assertEqual(body, {"name": "DownloadedEpisodesScan",
                                "path": "/shows/.offsite-tv-sonarr/Show.S01E01",
                                "downloadClientId": "ABC1", "importMode": "Move"})

    def test_radarr_key_from_config_xml(self):
        os.makedirs(os.path.join(self.tmp, "appdata", "radarr", "config"))
        with open(os.path.join(self.tmp, "appdata", "radarr", "config", "config.xml"), "w") as fh:
            fh.write("<Config><ApiKey>rk</ApiKey></Config>")
        self.assertEqual(sb.arr_api_key(self.cfg, "radarr"), "rk")

    def test_other_categories_are_left_alone(self):
        self.assertEqual(sb.arr_import(self.cfg, {"hash": "a", "category": "px-movies"}, "/x"), "")
        self.assertEqual(FakeArr.calls, [])

    def test_unreachable_app_is_not_an_import(self):
        self.cfg.arr_appdata = os.path.join(self.tmp, "none")
        with open(sb.BOT_ENV, "w") as fh:
            fh.write("RADARR_URL=http://127.0.0.1:9\nRADARR_API_KEY=x\n")
        note = sb.arr_import(self.cfg, {"hash": "a", "category": "radarr"}, "/mnt/HDD/downloads/offsite/radarr/M")
        self.assertFalse(note.endswith("importing"))


class QuietRuns(unittest.TestCase):
    """The timer runs every few minutes: a run that changes nothing doesn't rewrite state.json."""

    def setUp(self):
        self._dir, sb.STATE_DIR = sb.STATE_DIR, tempfile.mkdtemp()

    def tearDown(self):
        sb.STATE_DIR = self._dir

    def test_unchanged_state_is_not_written_again(self):
        st = sb.load_state()
        sb.save_state(st)
        path = os.path.join(sb.STATE_DIR, "state.json")
        os.utime(path, (1, 1))
        sb.save_state(sb.load_state())
        self.assertEqual(os.stat(path).st_mtime, 1)
        st["synced"]["h"] = {"name": "A"}
        sb.save_state(st)
        self.assertNotEqual(os.stat(path).st_mtime, 1)
        self.assertEqual(sb.load_state()["synced"], {"h": {"name": "A"}})


class CleanupAfterImport(unittest.TestCase):
    def setUp(self):
        env = os.path.join(tempfile.mkdtemp(), "offsite.env")
        with open(env, "w") as fh:
            fh.write("OFFSITE_QBIT_URL=x\n")
        self.cfg = sb.Config(env)
        now = time.time()
        self.t = {"hash": "h1", "category": "tv-sonarr", "tracker": "https://tracker.privindex.example/a",
                  "tags": "synced", "size": 10, "seeding_time": 11 * sb.DAY, "ratio": 0.2,
                  "added_on": now - 40 * sb.DAY}

    def test_privindex_grab_imported_by_sonarr_can_be_cleaned(self):
        st = {"synced": {"h1": {"path": "/gone/after/import", "arr_import": True}}, "notified": {}}
        self.assertEqual(sb.kind(self.t), "px")
        self.assertEqual(len(sb.cleanup_candidates(self.cfg, st, [self.t])), 1)

    def test_missing_copy_without_import_keeps_seeding(self):
        st = {"synced": {"h1": {"path": "/gone", "arr_import": False}}, "notified": {}}
        self.assertEqual(sb.cleanup_candidates(self.cfg, st, [self.t]), [])

    def test_hit_and_run_still_applies(self):
        self.t["seeding_time"] = 2 * sb.DAY
        st = {"synced": {"h1": {"path": "/gone", "arr_import": True}}, "notified": {}}
        self.assertEqual(sb.cleanup_candidates(self.cfg, st, [self.t]), [])


class SeedOnly(unittest.TestCase):
    """The bot's 🏹 Hunt grabs (category px-hunt) only seed: never copied to the Pi, cleaned up by
    the PX rules minus the Pi copy."""

    def setUp(self):
        env = os.path.join(tempfile.mkdtemp(), "offsite.env")
        with open(env, "w") as fh:
            # his real file sets OFFSITE_DEST with a px: catch-all: seed-only must still win
            fh.write("OFFSITE_QBIT_URL=x\nOFFSITE_DEST=px:/mnt/HDD/downloads/offsite\n")
        self.cfg = sb.Config(env)
        now = time.time()
        self.t = {"hash": "h9", "name": "Hunt.Release", "category": "px-hunt", "progress": 1,
                  "tracker": "https://tracker.privindex.example/a", "tags": "", "size": 10,
                  "seeding_time": 11 * sb.DAY, "ratio": 0.4, "added_on": now - 40 * sb.DAY}

    def test_default_categories(self):
        self.assertEqual(self.cfg.seed_only, {"px-hunt", "seed"})
        self.assertTrue(sb.seed_only(self.cfg, self.t))

    def test_never_copied_to_the_pi(self):
        self.assertEqual(sb.dest_for(self.cfg, self.t), "")
        self.assertEqual(sb.dest_for(self.cfg, dict(self.t, category="px-movies")), "/mnt/HDD/downloads/offsite")

    def test_cleaned_after_hit_and_run_without_a_pi_copy(self):
        st = {"synced": {}, "notified": {}}
        cands = sb.cleanup_candidates(self.cfg, st, [self.t])
        self.assertEqual(len(cands), 1)
        self.assertIn("40 days old", cands[0][1])

    def test_keeps_seeding_until_hit_and_run_done_or_while_downloading(self):
        st = {"synced": {}, "notified": {}}
        self.assertEqual(sb.cleanup_candidates(self.cfg, st, [dict(self.t, seeding_time=sb.DAY)]), [])
        self.assertEqual(sb.cleanup_candidates(self.cfg, st, [dict(self.t, progress=0.5)]), [])
        young = dict(self.t, added_on=time.time() - 12 * sb.DAY)
        with unittest.mock.patch.object(sb, "offsite_used_pct", return_value=50.0):
            self.assertEqual(sb.cleanup_candidates(self.cfg, st, [young]), [])

    def test_public_seed_only_goes_by_the_same_rules(self):
        # the bot's 🌱 Seed only answer on a public /dl grab: category seed, no PrivIndex tracker
        st = {"synced": {}, "notified": {}}
        pub = dict(self.t, category="seed", tracker="udp://open.example:1337/announce")
        self.assertEqual(len(sb.cleanup_candidates(self.cfg, st, [pub])), 1)
        self.assertEqual(sb.cleanup_candidates(self.cfg, st, [dict(pub, seeding_time=sb.DAY)]), [])
        self.assertEqual(sb.cleanup_candidates(self.cfg, st, [dict(pub, private=True)]), [])
        # in doubt (no working tracker, a private indexer in the magnet): kept, like a private one
        self.assertEqual(sb.cleanup_candidates(self.cfg, st, [dict(pub, tracker="")]), [])
        mag = "magnet:?xt=urn:btih:a&tr=https%3A%2F%2Ft.bookindex.example%2Ftracker.php"
        self.assertEqual(sb.cleanup_candidates(self.cfg, st, [dict(pub, tracker="", magnet_uri=mag)]), [])
        self.assertEqual(sb.cleanup_candidates(self.cfg, st, [dict(pub, magnet_uri=mag)]), [])
        bkx = dict(pub, tracker="https://t.bookindex.example/tracker.php/k/announce")
        self.assertEqual(sb.cleanup_candidates(self.cfg, st, [bkx]), [])       # BKX: never deleted
        self.assertEqual(sb.cleanup_candidates(self.cfg, st, [dict(pub, category="sb-movies")]), [])

    def test_can_be_switched_off(self):
        env = os.path.join(tempfile.mkdtemp(), "offsite.env")
        with open(env, "w") as fh:
            fh.write("OFFSITE_QBIT_URL=x\nOFFSITE_SEED_ONLY=off\n")
        self.assertEqual(sb.Config(env).seed_only, set())

    def test_run_copies_nothing_and_says_nothing(self):
        saved = {k: getattr(sb, k) for k in ("Qbit", "copy_one", "telegram", "STATE_DIR", "offsite_used_pct")}
        sb.offsite_used_pct = lambda cfg, st: 10.0
        sb.STATE_DIR = tempfile.mkdtemp()
        copies, sent = [], []
        t = dict(self.t, added_on=time.time())

        class Q:
            def files(s, h): return [{"name": "x.mkv", "size": 5}]
            def __init__(s, cfg): pass
            def login(s): pass
            def torrents(s): return [t]
            def add_tag(s, h, tag): pass
        sb.Qbit = Q
        sb.copy_one = lambda *a: copies.append(a) or (True, "/x", "", 0.0)
        sb.telegram = lambda cfg, text: sent.append(text)
        try:
            self.cfg.quota_warn_pct = 0
            sb.run(self.cfg, dry=False)
        finally:
            for k, v in saved.items():
                setattr(sb, k, v)
        self.assertEqual(copies, [])
        self.assertEqual(sent, [])


class StopPublic(unittest.TestCase):
    """Only PrivIndex and BookIndex torrents keep seeding on the offsite box."""
    BASE = {"progress": 1, "state": "uploading", "category": "radarr",
            "tracker": "udp://open.example:1337/announce", "magnet_uri": ""}

    def pick(self, **kw):
        t = dict(self.BASE, hash="a" * 40, name="x", **kw)
        return [x["hash"] for x in sb.public_seeding([t])]

    def test_public_finished_torrent_is_stopped(self):
        self.assertEqual(self.pick(), ["a" * 40])
        self.assertEqual(self.pick(state="stalledUP", category="sb-movies"), ["a" * 40])

    def test_private_indexers_keep_seeding(self):
        self.assertEqual(self.pick(tracker="https://tracker.privindex.example/a/k/announce"), [])
        self.assertEqual(self.pick(tracker="https://tracker.privindex-cdn.example/a/k/announce"), [])
        self.assertEqual(self.pick(tracker="https://t.bookindex.example/tracker.php/k/announce"), [])
        self.assertEqual(self.pick(category="px-movies"), [])
        self.assertEqual(self.pick(category="bkx"), [])

    def test_seed_only_categories_keep_seeding(self):
        t = dict(self.BASE, hash="a" * 40, name="x", category="seed")
        self.assertEqual(sb.public_seeding([t], {"seed", "px-hunt"}), [])
        self.assertEqual([x["hash"] for x in sb.public_seeding([t])], ["a" * 40])

    def test_when_in_doubt_it_keeps_seeding(self):
        self.assertEqual(self.pick(tracker=""), [])               # tracker not known yet
        self.assertEqual(self.pick(private=True), [])             # qBittorrent 5 says private
        self.assertEqual(self.pick(magnet_uri="magnet:?xt=urn:btih:a&tr=https%3A%2F%2Ftracker.privindex.example"), [])

    def test_unfinished_or_stopped_is_left_alone(self):
        self.assertEqual(self.pick(progress=0.5, state="downloading"), [])
        self.assertEqual(self.pick(state="stoppedUP"), [])
        self.assertEqual(self.pick(state="pausedUP"), [])

    def test_stop_falls_back_to_pause_on_qbittorrent_4(self):
        q = sb.Qbit.__new__(sb.Qbit)
        calls = []

        def req(path, form=None, timeout=30):
            calls.append(path)
            if path.endswith("/stop"):
                raise sb.QbitError(f"{path}: HTTP 404")
            return b""
        q._req = req
        q.stop(["a" * 40])
        self.assertEqual(calls, ["/api/v2/torrents/stop", "/api/v2/torrents/pause"])

    def test_expired_login_logs_in_again_once(self):
        import io
        import urllib.error
        q = sb.Qbit.__new__(sb.Qbit)
        q.base, q.user, q.pw = "http://sb", "u", "p"
        calls, state = [], {"logged_in": False}

        class Op:
            def open(self, req, timeout=30):
                path = req.full_url[len("http://sb"):]
                calls.append(path)
                if path == "/api/v2/auth/login":
                    state["logged_in"] = True
                    return io.BytesIO(b"Ok.")
                if not state["logged_in"]:
                    raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, None)
                return io.BytesIO(b"")
        q.op = Op()
        q.add_tag("a" * 40, "copied")
        self.assertEqual(calls, ["/api/v2/torrents/addTags", "/api/v2/auth/login", "/api/v2/torrents/addTags"])
        # still refused after logging in again: an error, not a loop
        state["logged_in"] = False
        q.login = lambda: None
        calls.clear()
        with self.assertRaises(sb.QbitError):
            q.add_tag("a" * 40, "copied")
        self.assertEqual(calls, ["/api/v2/torrents/addTags", "/api/v2/torrents/addTags"])

    def test_on_by_default(self):
        env = os.path.join(tempfile.mkdtemp(), "offsite.env")
        with open(env, "w") as fh:
            fh.write("OFFSITE_QBIT_URL=x\n")
        self.assertTrue(sb.Config(env).stop_public)
        with open(env, "w") as fh:
            fh.write("OFFSITE_QBIT_URL=x\nOFFSITE_STOP_PUBLIC=off\n")
        self.assertFalse(sb.Config(env).stop_public)


class Incoming(unittest.TestCase):
    """New copies wait outside the library, so Plex and Jellyfin never list half a folder."""
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.env = os.path.join(self.tmp, "offsite.env")
        with open(self.env, "w") as fh:
            fh.write("OFFSITE_QBIT_URL=x\n")
        # the temp folders are on the same drive as / here; the SD card guard has its own test
        self._root, sb.on_root_drive = sb.on_root_drive, lambda p: False

    def tearDown(self):
        sb.on_root_drive = self._root

    def test_never_copies_onto_the_sd_card(self):
        sb.on_root_drive = lambda p: True      # the pool isn't mounted: its folder is on /
        lib = os.path.join(self.tmp, "storage", "shows")
        os.makedirs(lib)
        ran = []
        before = sb.transfer_cmd
        sb.transfer_cmd = lambda *a: ran.append(a) or ("rsync", ["true"])
        try:
            ok, _, msg = sb.copy_one(sb.Config(self.env), {"hash": "a" * 40, "content_path": "/x/Show",
                                                           "size": 1}, lib, False)[:3]
        finally:
            sb.transfer_cmd = before
        self.assertFalse(ok)
        self.assertIn("SD card", msg)
        self.assertEqual(ran, [])
        self.assertEqual(os.listdir(lib), [])
        with open(self.env, "a") as fh:
            fh.write("OFFSITE_SD_GUARD=off\n")
        self.assertFalse(sb.Config(self.env).sd_guard)

    def test_root_drive_check_walks_up_to_a_folder_that_exists(self):
        sb.on_root_drive = self._root
        self.assertTrue(sb.on_root_drive("/"))
        self.assertTrue(sb.on_root_drive("/no/such/folder/anywhere"))

    def test_next_to_the_library_by_default(self):
        cfg = sb.Config(self.env)
        # hidden inside the destination by default: same drive, never the SD card behind /storage
        self.assertEqual(sb.incoming_dir(cfg, "/storage/shows"), "/storage/shows/.offsite-incoming")
        self.assertEqual(sb.incoming_dir(cfg, "/storage/movies/"), "/storage/movies/.offsite-incoming")
        with open(self.env, "a") as fh:
            fh.write("OFFSITE_INCOMING=/big/stage/\n")
        self.assertEqual(sb.incoming_dir(sb.Config(self.env), "/storage/shows"), "/big/stage/shows")

    def _copy(self, cfg, lib, rename=None, wrap=False):
        before = sb.transfer_cmd

        def fake_transfer(cfg, remote, target, name):   # the "copy": write the file into target
            if wrap:
                before(cfg, remote, target, name)   # let a test see the target too
            os.makedirs(os.path.join(target, name), exist_ok=True)
            with open(os.path.join(target, name, "ep.mkv"), "wb") as fh:
                fh.write(b"x" * 10)
            return "rsync", ["true"]
        t = {"hash": "a" * 40, "content_path": "/home/u/downloads/Show.S01", "size": 10}
        orig = sb.transfer_cmd, sb.os.rename
        sb.transfer_cmd = fake_transfer
        if rename:
            sb.os.rename = rename
        try:
            ok, path, msg, _ = sb.copy_one(cfg, t, lib, False)
            return ok, path, msg
        finally:
            sb.transfer_cmd, sb.os.rename = orig

    def test_copy_lands_in_the_library_and_staging_is_left_empty(self):
        lib = os.path.join(self.tmp, "storage", "shows")
        os.makedirs(lib)
        ok, path, msg = self._copy(sb.Config(self.env), lib)
        self.assertTrue(ok, msg)
        self.assertEqual(path, os.path.join(lib, "Show.S01"))
        self.assertTrue(os.path.isfile(os.path.join(lib, "Show.S01", "ep.mkv")))
        self.assertFalse(os.path.exists(os.path.join(lib, ".offsite-incoming")))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "storage", "offsite-incoming", "shows")))

    def test_sonarr_grab_stays_inside_the_library_drive(self):
        # tv-sonarr lands in a hidden folder of the library: staged next to it, renamed in, and
        # Sonarr's import from there to /shows/<Show> is a rename too (no second copy)
        lib = os.path.join(self.tmp, "storage", "shows")
        dest = os.path.join(lib, ".offsite-tv-sonarr")
        os.makedirs(lib)
        ok, path, msg = self._copy(sb.Config(self.env), dest)
        self.assertTrue(ok, msg)
        self.assertEqual(path, os.path.join(dest, "Show.S01"))
        self.assertTrue(os.path.isfile(os.path.join(dest, "Show.S01", "ep.mkv")))
        self.assertEqual(os.listdir(dest), ["Show.S01"])            # staging folder removed
        self.assertEqual(sorted(os.listdir(lib)), [".offsite-tv-sonarr"])   # nothing visible to Plex

    def test_staging_on_another_drive_is_copied_in(self):
        import errno as _errno
        real = os.rename

        def cross_drive(a, b):
            if os.sep + os.path.join("storage", "offsite-incoming") + os.sep in a:   # the outside staging
                raise OSError(_errno.EXDEV, "Invalid cross-device link")
            if a.startswith(lib) and os.path.basename(b) == "Show.S01":
                seen.append(a)   # what was renamed into the library
            return real(a, b)
        seen = []
        lib = os.path.join(self.tmp, "storage", "shows")
        os.makedirs(lib)
        with open(self.env, "a") as fh:   # staging set to another drive
            fh.write(f"OFFSITE_INCOMING={os.path.join(self.tmp, 'storage', 'offsite-incoming')}\n")
        ok, path, msg = self._copy(sb.Config(self.env), lib, rename=cross_drive)
        self.assertTrue(ok, msg)
        self.assertTrue(os.path.isfile(os.path.join(lib, "Show.S01", "ep.mkv")))
        # copied into a hidden folder on the library's drive, then renamed in whole
        self.assertEqual(len(seen), 1)
        self.assertIn(os.sep + ".offsite-incoming" + os.sep, seen[0])
        self.assertFalse(os.path.exists(os.path.join(lib, ".offsite-incoming")))

    def test_copy_started_in_the_old_staging_is_finished_there(self):
        lib = os.path.join(self.tmp, "downloads", "audiobooks")
        old = os.path.join(lib, ".offsite-incoming", "Show.S01")
        os.makedirs(old)
        with open(os.path.join(old, "part.mkv"), "wb") as fh:
            fh.write(b"x" * 4)
        targets = []
        real = sb.transfer_cmd

        def record(cfg, remote, target, name):
            targets.append(target)
            return "rsync", ["true"]
        sb.transfer_cmd = record
        try:
            self._copy(sb.Config(self.env), lib, wrap=True)
        finally:
            sb.transfer_cmd = real
        self.assertEqual(targets, [os.path.join(lib, ".offsite-incoming")])
        self.assertTrue(os.path.isfile(os.path.join(lib, "Show.S01", "ep.mkv")))
        self.assertFalse(os.path.exists(os.path.join(lib, ".offsite-incoming")))


class NoEarlyScan(unittest.TestCase):
    """A Sonarr/Radarr grab isn't in the library until it's imported: no whole-library scan then,
    the bot scans its folder after the import and says "Ready to watch" once Plex lists it."""

    def setUp(self):
        self._dir, sb.STATE_DIR = sb.STATE_DIR, tempfile.mkdtemp()
        env = os.path.join(self.tmp_dir(), "offsite.env")
        with open(env, "w") as fh:
            fh.write("OFFSITE_QBIT_URL=x\n")
        self.cfg = sb.Config(env)
        self.saved = {k: getattr(sb, k) for k in ("Qbit", "copy_one", "arr_import", "rescan_libraries",
                                                    "telegram", "dest_for", "cleanup_candidates")}
        self.sent, self.scans = [], []

        class Q:
            def files(s, h): return [{"name": "x.mkv", "size": 5}]
            def __init__(s, cfg): pass
            def login(s): pass
            def torrents(s): return [{"hash": "h1", "name": "Show.S01E01.mkv", "progress": 1,
                                      "category": self.cat, "size": 5, "tags": ""}]
            def add_tag(s, h, t): pass

        sb.Qbit = Q
        sb.dest_for = lambda cfg, t: "/storage/shows/.offsite-tv-sonarr"
        sb.copy_one = lambda cfg, t, d, dry: (True, d + "/Show.S01E01.mkv", "5 B, rclone", 42.0)
        sb.rescan_libraries = lambda: self.scans.append(1) or ["Plex"]
        sb.telegram = lambda cfg, text: self.sent.append(text)
        sb.cleanup_candidates = lambda cfg, st, t: []

    def tmp_dir(self):
        return tempfile.mkdtemp()

    def tearDown(self):
        sb.STATE_DIR = self._dir
        for k, v in self.saved.items():
            setattr(sb, k, v)

    def test_sonarr_import_skips_the_early_scan(self):
        self.cat = "tv-sonarr"
        sb.arr_import = lambda cfg, t, p: "Sonarr importing"
        sb.run(self.cfg, dry=False)
        self.assertEqual(self.scans, [])
        self.assertIn("Ready to watch", self.sent[0])
        self.assertNotIn("scanning", self.sent[0])

    def test_other_copies_still_scan(self):
        self.cat = "manual"
        sb.arr_import = lambda cfg, t, p: ""
        sb.run(self.cfg, dry=False)
        self.assertEqual(self.scans, [1])
        self.assertIn("Plex scanning", self.sent[0])


class PublicCleanup(unittest.TestCase):
    """Public torrents leave the offsite box once the Pi has them; private ones never do."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.env = os.path.join(self.tmp, "offsite.env")
        with open(self.env, "w") as fh:
            fh.write("OFFSITE_QBIT_URL=x\n")
        self.cfg = sb.Config(self.env)
        self.copy = os.path.join(self.tmp, "Movie.2024.1080p")
        os.makedirs(self.copy)
        with open(os.path.join(self.copy, "movie.mkv"), "wb") as fh:
            fh.write(b"x" * 100)
        self.t = {"hash": "a" * 40, "name": "Movie.2024.1080p", "progress": 1, "state": "stoppedUP",
                  "category": "sb-movies", "tags": "synced", "size": 100, "tracker": "", "private": False}
        self.st = {"synced": {"a" * 40: {"path": self.copy, "size": 100}}, "notified": {}}
        self.trackers = [{"url": "** [DHT] **"}, {"url": "udp://open.example:1337/announce"}]
        test = self

        class Q:
            def files(s, h): return [{"name": "x.mkv", "size": 5}]
            def trackers(s, h):
                return test.trackers
            def properties(s, h):
                return {"is_private": False}
        self.qb = Q()

    def pick(self, imported=lambda cfg, app, h: True):
        return [t["hash"] for t, _ in sb.public_cleanup_candidates(self.cfg, self.st, [self.t], self.qb,
                                                                    imported=imported)]

    def test_on_by_default_and_follows_stop_public(self):
        self.assertEqual(self.cfg.public_delete, "on")
        for line, want in (("OFFSITE_PUBLIC_DELETE=dry", "dry"), ("OFFSITE_PUBLIC_DELETE=off", "off"),
                           ("OFFSITE_STOP_PUBLIC=off", "off")):
            with open(self.env, "w") as fh:
                fh.write(f"OFFSITE_QBIT_URL=x\n{line}\n")
            self.assertEqual(sb.Config(self.env).public_delete, want, line)

    def test_public_bot_grab_with_full_copy_on_the_pi(self):
        self.assertEqual(self.pick(), ["a" * 40])

    def test_short_or_missing_copy_stays(self):
        self.t["size"] = 101
        self.assertEqual(self.pick(), [])
        self.st["synced"]["a" * 40]["path"] = os.path.join(self.tmp, "gone")
        self.t["size"] = 100
        self.assertEqual(self.pick(), [])

    def test_not_synced_yet_or_still_seeding_stays(self):
        self.t["tags"] = ""
        self.assertEqual(self.pick(), [])
        self.t["tags"] = "synced"
        self.t["state"] = "uploading"         # step 0 stops it first; deleted on a later run
        self.assertEqual(self.pick(), [])
        self.t["state"] = "stoppedUP"
        self.st["synced"] = {}
        self.assertEqual(self.pick(), [])

    def test_private_indexers_never_go(self):
        self.trackers = [{"url": "https://tracker.privindex.example/a/k/announce"}]
        self.assertEqual(self.pick(), [])
        self.trackers = [{"url": "https://t.bookindex.example/tracker.php/k/announce"}]
        self.assertEqual(self.pick(), [])
        self.trackers = [{"url": "udp://open.example:1337/announce"}]
        for kw in ({"private": True}, {"category": "px-movies"}, {"category": "bkx"},
                   {"magnet_uri": "magnet:?xt=urn:btih:a&tr=https%3A%2F%2Ftracker.privindex.example"}):
            t = dict(self.t, **kw)
            self.assertEqual(sb.public_cleanup_candidates(self.cfg, self.st, [t], self.qb,
                                                          imported=lambda *a: True), [], kw)

    def test_when_in_doubt_it_stays(self):
        self.trackers = [{"url": "** [DHT] **"}, {"url": "** [PeX] **"}]   # no real tracker
        self.assertEqual(self.pick(), [])
        self.trackers = [{"url": "udp://open.example:1337/announce"}]
        del self.t["private"]                                               # qBittorrent 4
        self.qb.properties = lambda h: {}                                   # doesn't say
        self.assertEqual(self.pick(), [])
        self.qb.properties = lambda h: {"is_private": False}
        self.assertEqual(self.pick(), ["a" * 40])

        def boom(h):
            raise sb.QbitError("HTTP 500")
        self.qb.trackers = boom
        self.assertEqual(self.pick(), [])

    def test_sonarr_grab_waits_for_the_import(self):
        self.t["category"] = "tv-sonarr"
        self.st["synced"]["a" * 40]["path"] = os.path.join(self.tmp, "moved-by-sonarr")
        self.assertEqual(self.pick(imported=lambda cfg, app, h: False), [])
        self.assertEqual(self.pick(imported=lambda cfg, app, h: None), [])    # can't tell
        self.assertEqual(self.pick(imported=lambda cfg, app, h: app == "sonarr"), ["a" * 40])

    def test_arr_history_check(self):
        seen = {}

        class R:
            def __init__(s, body): s.body = body
            def read(s): return s.body
            def __enter__(s): return s
            def __exit__(s, *a): return False

        def fake_open(req, timeout=15):
            seen["url"] = req.full_url
            return R(json.dumps({"records": [{"eventType": "grabbed", "downloadId": "AB"},
                                             {"eventType": "downloadFolderImported", "downloadId": "AB"}]}).encode())
        saved = (sb.arr_api_key, sb.urllib.request.urlopen)
        sb.arr_api_key = lambda cfg, app: "k"
        sb.urllib.request.urlopen = fake_open
        try:
            self.assertTrue(sb.arr_imported(self.cfg, "sonarr", "ab"))
            self.assertIn("downloadId=AB", seen["url"])
            sb.urllib.request.urlopen = lambda req, timeout=15: R(b'{"records": [{"eventType": "grabbed"}]}')
            self.assertFalse(sb.arr_imported(self.cfg, "radarr", "ab"))
            sb.arr_api_key = lambda cfg, app: ""
            self.assertIsNone(sb.arr_imported(self.cfg, "sonarr", "ab"))
        finally:
            sb.arr_api_key, sb.urllib.request.urlopen = saved


class PublicCleanupRun(unittest.TestCase):
    """run(): deletes on, reports on dry, never with --dry-run."""

    def setUp(self):
        self._dir, sb.STATE_DIR = sb.STATE_DIR, tempfile.mkdtemp()
        self.env = os.path.join(tempfile.mkdtemp(), "offsite.env")
        self.saved = {k: getattr(sb, k) for k in ("Qbit", "telegram", "public_cleanup_candidates",
                                                    "cleanup_candidates", "recovered")}
        self.sent, self.deleted = [], []
        test = self

        class Q:
            def files(s, h): return [{"name": "x.mkv", "size": 5}]
            def __init__(s, cfg): pass
            def login(s): pass
            def torrents(s): return [{"hash": "h1", "name": "Movie", "progress": 1, "state": "stoppedUP",
                                      "category": "sb-movies", "size": 5, "tags": "synced"}]
            def delete(s, h): test.deleted.append(h)
        sb.Qbit = Q
        sb.telegram = lambda cfg, text: self.sent.append(text)
        sb.cleanup_candidates = lambda cfg, st, t: []
        sb.public_cleanup_candidates = lambda cfg, st, ts, qb: [(ts[0], "public, on the Pi (5 B)")]
        sb.recovered = lambda cfg, st: None
        with open(os.path.join(sb.STATE_DIR, "state.json"), "w") as fh:
            json.dump({"synced": {"h1": {"path": "/x", "size": 5}}}, fh)

    def tearDown(self):
        sb.STATE_DIR = self._dir
        for k, v in self.saved.items():
            setattr(sb, k, v)

    def cfg(self, line=""):
        with open(self.env, "w") as fh:
            fh.write(f"OFFSITE_QBIT_URL=x\n{line}\n")
        return sb.Config(self.env)

    def test_live_deletes_and_tells_once(self):
        sb.run(self.cfg(), dry=False)
        self.assertEqual(self.deleted, ["h1"])
        self.assertEqual(len(self.sent), 1)
        self.assertIn("still on the Pi", self.sent[0])
        self.assertTrue(sb.load_state()["synced"]["h1"]["deleted_on_offsite"])

    def test_dry_only_reports_once(self):
        cfg = self.cfg("OFFSITE_PUBLIC_DELETE=dry")
        sb.run(cfg, dry=False)
        sb.run(cfg, dry=False)
        self.assertEqual(self.deleted, [])
        self.assertEqual(len(self.sent), 1)
        self.assertIn("dry run", self.sent[0])

    def test_dry_run_flag_deletes_nothing(self):
        sb.run(self.cfg(), dry=True)
        self.assertEqual(self.deleted, [])
        self.assertEqual(self.sent, [])


class QuotaWarning(unittest.TestCase):
    """A Telegram warning when the offsite box nears its quota: once, again after 24 h, ✅ when back under."""

    def setUp(self):
        self.env = os.path.join(tempfile.mkdtemp(), "offsite.env")
        self.saved = {k: getattr(sb, k) for k in ("telegram", "offsite_used_pct")}
        self.sent, self.pct = [], 95.0
        sb.telegram = lambda cfg, text: self.sent.append(text)
        sb.offsite_used_pct = lambda cfg, st: self.pct
        self.st = {"synced": {"h1": {"path": "/x"}}, "usage": {"used": 1_900_000_000_000, "at": time.time()},
                   "quota_warn": None}
        self.torrents = [{"hash": "h1", "size": 40_000_000_000}, {"hash": "h2", "size": 5}]

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(sb, k, v)

    def cfg(self, line=""):
        with open(self.env, "w") as fh:
            fh.write(f"OFFSITE_QBIT_URL=x\nOFFSITE_SSH_HOST=h\nOFFSITE_QUOTA_GB=2000\n{line}\n")
        return sb.Config(self.env)

    def test_on_by_default_at_90(self):
        self.assertEqual(self.cfg().quota_warn_pct, 90.0)
        self.assertEqual(self.cfg("OFFSITE_QUOTA_WARN_PCT=off").quota_warn_pct, 0.0)
        self.assertEqual(self.cfg("OFFSITE_QUOTA_WARN_PCT=85").quota_warn_pct, 85.0)
        self.assertEqual(self.cfg("OFFSITE_QUOTA_WARN_PCT=lots").quota_warn_pct, 90.0)

    def test_warns_once_with_what_is_on_the_pi(self):
        cfg = self.cfg()
        sb.quota_check(cfg, self.st, self.torrents, dry=False)
        sb.quota_check(cfg, self.st, self.torrents, dry=False)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("95% full (1900 of 2000 GB)", self.sent[0])
        self.assertIn("1 torrent(s) there are already on the Pi (40 GB)", self.sent[0])
        self.assertIn("OFFSITE_DELETE_DRY_RUN=false", self.sent[0])     # PX clean-up still dry by default

    def test_again_after_a_day(self):
        cfg = self.cfg()
        sb.quota_check(cfg, self.st, self.torrents, dry=False)
        self.st["quota_warn"]["at"] -= sb.QUOTA_REMIND + 1
        sb.quota_check(cfg, self.st, self.torrents, dry=False)
        self.assertEqual(len(self.sent), 2)

    def test_back_under_says_so_once_without_flapping(self):
        cfg = self.cfg()
        sb.quota_check(cfg, self.st, self.torrents, dry=False)
        self.pct = 88.0                      # under 90 but within the gap: nothing yet
        sb.quota_check(cfg, self.st, self.torrents, dry=False)
        self.assertEqual(len(self.sent), 1)
        self.pct = 70.0
        sb.quota_check(cfg, self.st, self.torrents, dry=False)
        sb.quota_check(cfg, self.st, self.torrents, dry=False)
        self.assertEqual(len(self.sent), 2)
        self.assertIn("room again", self.sent[1])
        self.assertIsNone(self.st["quota_warn"])

    def test_quiet_below_off_dry_or_unknown(self):
        self.pct = 50.0
        sb.quota_check(self.cfg(), self.st, self.torrents, dry=False)
        self.pct = 99.0
        sb.quota_check(self.cfg("OFFSITE_QUOTA_WARN_PCT=off"), self.st, self.torrents, dry=False)
        sb.quota_check(self.cfg(), self.st, self.torrents, dry=True)
        self.pct = None                      # du failed
        sb.quota_check(self.cfg(), self.st, self.torrents, dry=False)
        self.assertEqual(self.sent, [])
        self.assertIsNone(self.st["quota_warn"])

    def test_a_failing_check_never_stops_the_run(self):
        self.saved["Qbit"] = sb.Qbit
        self._dir, sb.STATE_DIR = sb.STATE_DIR, tempfile.mkdtemp()
        self.addCleanup(setattr, sb, "STATE_DIR", self._dir)

        class Q:
            def files(s, h): return [{"name": "x.mkv", "size": 5}]
            def __init__(s, cfg): pass
            def login(s): pass
            def torrents(s): return []
        sb.Qbit = Q

        def boom(cfg, st):
            raise OSError("ssh missing")
        sb.offsite_used_pct = boom
        self.assertEqual(sb.run(self.cfg(), dry=False), 0)


class SftpTuning(unittest.TestCase):
    """Bigger SFTP packets and a fast cipher, only with an rclone that knows the flags."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.saved = (sb.rclone_knows, sb.cpu_has_aes)
        self.addCleanup(lambda: (setattr(sb, "rclone_knows", self.saved[0]),
                                 setattr(sb, "cpu_has_aes", self.saved[1])))
        sb.rclone_knows = lambda flag: True

    def cfg(self, *lines):
        env = os.path.join(self.tmp, "offsite.env")
        with open(env, "w") as fh:
            fh.write("\n".join(("OFFSITE_QBIT_URL=x", "OFFSITE_TRANSFER=rclone") + lines) + "\n")
        return sb.Config(env)

    def test_pi4_gets_big_packets_and_chacha_first(self):
        sb.cpu_has_aes = lambda: False
        flags = sb.sftp_flags(self.cfg())
        self.assertIn("--sftp-chunk-size=255k", flags)
        self.assertIn("--sftp-ciphers=" + sb.CHACHA_FIRST, flags)
        self.assertTrue(sb.CHACHA_FIRST.startswith("chacha20-poly1305@openssh.com "))
        self.assertIn("aes128-ctr", sb.CHACHA_FIRST)          # still matches a server without ChaCha20
        self.assertFalse(any(f.startswith("--sftp-concurrency") for f in flags))

    def test_cpu_with_aes_keeps_rclones_cipher_order(self):
        sb.cpu_has_aes = lambda: True
        flags = sb.sftp_flags(self.cfg())
        self.assertEqual(flags, ["--sftp-chunk-size=255k", "--sftp-idle-timeout=2m"])

    def test_settings_off_and_own_values(self):
        sb.cpu_has_aes = lambda: False
        self.assertEqual(sb.sftp_flags(self.cfg("OFFSITE_SFTP_CHUNK=off", "OFFSITE_SFTP_CIPHERS=off")),
                         ["--sftp-idle-timeout=2m"])   # not a setting: always on when rclone knows it
        flags = sb.sftp_flags(self.cfg("OFFSITE_SFTP_CHUNK=128k", "OFFSITE_SFTP_CONCURRENCY=128",
                                       "OFFSITE_SFTP_CIPHERS=aes256-ctr"))
        self.assertEqual(flags, ["--sftp-chunk-size=128k", "--sftp-concurrency=128", "--sftp-ciphers=aes256-ctr",
                                 "--sftp-idle-timeout=2m"])

    def test_old_rclone_gets_none_of_them(self):
        sb.cpu_has_aes = lambda: False
        sb.rclone_knows = lambda flag: flag == "--sftp-chunk-size"
        self.assertEqual(sb.sftp_flags(self.cfg()), ["--sftp-chunk-size=255k"])
        sb.rclone_knows = lambda flag: False
        self.assertEqual(sb.sftp_flags(self.cfg()), [])

    def test_flags_are_in_the_rclone_command_only(self):
        sb.cpu_has_aes = lambda: False
        with unittest.mock.patch.object(sb.shutil, "which", return_value="/usr/bin/rclone"):
            tool, cmd = sb.transfer_cmd(self.cfg(), "/home/u/done/Movie", "/storage/movies/.offsite-incoming", "Movie")
        self.assertEqual(tool, "rclone")
        self.assertIn("--sftp-chunk-size=255k", cmd)
        self.assertEqual(cmd[2:4][1], "/storage/movies/.offsite-incoming/Movie")   # positionals unchanged
        tool, cmd = sb.transfer_cmd(self.cfg("OFFSITE_TRANSFER=rsync"), "/r/Movie", "/t", "Movie")
        self.assertFalse(any("sftp" in a for a in cmd))

    def test_rclone_knows_reads_help_flags_once(self):
        sb.rclone_knows = self.saved[0]
        sb._rclone_flags.clear()
        self.addCleanup(sb._rclone_flags.clear)
        out = "      --sftp-chunk-size SizeSuffix   Upload and download chunk size (default 32Ki)\n"
        with unittest.mock.patch.object(sb.subprocess, "run",
                                        return_value=unittest.mock.Mock(stdout=out)) as run:
            self.assertTrue(sb.rclone_knows("--sftp-chunk-size"))
            self.assertFalse(sb.rclone_knows("--sftp-ciphers"))
        self.assertEqual(run.call_count, 1)

    def test_cpu_has_aes(self):
        def has(text):
            path = os.path.join(self.tmp, "cpuinfo")
            with open(path, "w") as fh:
                fh.write(text)
            return sb.cpu_has_aes(path)
        self.assertFalse(has("processor\t: 0\nFeatures\t: fp asimd evtstrm crc32 cpuid\n"))      # Pi 4
        self.assertTrue(has("processor\t: 0\nFeatures\t: fp asimd evtstrm aes pmull sha1 sha2 crc32\n"))  # Pi 5
        self.assertTrue(has("flags\t\t: fpu vme sse2 aes avx\n"))                                   # a PC
        self.assertTrue(sb.cpu_has_aes(os.path.join(self.tmp, "missing")))   # unknown: change nothing


class OneBadTorrent(unittest.TestCase):
    """One torrent that can't copy (no path yet, the drive isn't mounted, a copy that raises) is
    reported on Telegram and skipped: the others in the same run still copy."""

    def setUp(self):
        self._dir, sb.STATE_DIR = sb.STATE_DIR, tempfile.mkdtemp()
        self.env = os.path.join(tempfile.mkdtemp(), "offsite.env")
        with open(self.env, "w") as fh:
            fh.write("OFFSITE_QBIT_URL=x\nOFFSITE_PUBLIC_DELETE=off\n")
        self.saved = {k: getattr(sb, k) for k in ("Qbit", "copy_one", "arr_import", "rescan_libraries",
                                                    "telegram", "dest_for", "cleanup_candidates",
                                                    "on_root_drive")}
        self.sent, self.copied, self.torrents = [], [], []
        test = self

        class Q:
            def files(s, h): return [{"name": "x.mkv", "size": 5}]
            def __init__(s, cfg): pass
            def login(s): pass
            def torrents(s): return [dict(t) for t in test.torrents]
            def add_tag(s, h, t): pass

        sb.Qbit = Q
        sb.dest_for = lambda cfg, t: "/storage/movies/.offsite-radarr"
        sb.arr_import = lambda cfg, t, p: ""
        sb.rescan_libraries = lambda: []
        sb.telegram = lambda cfg, text: self.sent.append(text)
        sb.cleanup_candidates = lambda cfg, st, t: []
        real = self.saved["copy_one"]

        def copy(cfg, t, d, dry):
            if t["hash"] == "boom":
                raise OSError(5, "Input/output error")
            if t["hash"].startswith("ok"):
                self.copied.append(t["hash"])
                return True, d + "/" + t["name"], "5 B, rclone", 1.0
            return real(cfg, t, d, dry)      # the real checks: no content_path, SD card guard
        sb.copy_one = copy

    def tearDown(self):
        sb.STATE_DIR = self._dir
        for k, v in self.saved.items():
            setattr(sb, k, v)

    @staticmethod
    def t(h, **kw):
        return {"hash": h, "name": h, "progress": 1, "category": "radarr", "size": 5, "tags": "",
                "content_path": "/home/x/downloads/" + h, "added_on": 1000, **kw}

    def test_failed_torrents_are_reported_and_the_rest_still_copy(self):
        sb.on_root_drive = lambda p: False
        self.torrents = [self.t("nopath", content_path=""), self.t("boom"), self.t("ok1"), self.t("ok2")]
        self.assertEqual(sb.run(sb.Config(self.env), dry=False), 1)
        self.assertEqual(self.copied, ["ok1", "ok2"])
        self.assertEqual(set(sb.load_state()["synced"]), {"ok1", "ok2"})
        problem = [m for m in self.sent if "❌" in m]
        self.assertEqual(len(problem), 1)
        self.assertIn("nopath: no content_path", problem[0])
        self.assertIn("boom: copy failed (OSError", problem[0])

    def test_drive_not_mounted_is_reported_not_a_crash(self):
        sb.on_root_drive = lambda p: True     # the drive isn't mounted: its folder is on the SD card
        self.torrents = [self.t("sd"), self.t("ok1")]
        self.assertEqual(sb.run(sb.Config(self.env), dry=False), 1)
        self.assertEqual(self.copied, ["ok1"])
        self.assertTrue(any("SD card" in m for m in self.sent))


class Regrab(unittest.TestCase):
    """A torrent the sync deleted from the offsite box and that's grabbed again copies to the Pi again."""

    def setUp(self):
        self._dir, sb.STATE_DIR = sb.STATE_DIR, tempfile.mkdtemp()
        self.env = os.path.join(tempfile.mkdtemp(), "offsite.env")
        with open(self.env, "w") as fh:
            fh.write("OFFSITE_QBIT_URL=x\nOFFSITE_PUBLIC_DELETE=off\n")
        self.saved = {k: getattr(sb, k) for k in ("Qbit", "copy_one", "arr_import", "rescan_libraries",
                                                    "telegram", "dest_for", "cleanup_candidates")}
        self.copied, self.added_on = [], 0
        test = self

        class Q:
            def files(s, h): return [{"name": "x.mkv", "size": 5}]
            def __init__(s, cfg): pass
            def login(s): pass
            def torrents(s): return [{"hash": "h1", "name": "Movie", "progress": 1, "category": "radarr",
                                      "size": 5, "tags": "", "content_path": "/x/Movie",
                                      "added_on": test.added_on}]
            def add_tag(s, h, t): pass

        sb.Qbit = Q
        sb.dest_for = lambda cfg, t: "/storage/movies"
        sb.arr_import = lambda cfg, t, p: ""
        sb.rescan_libraries = lambda: []
        sb.telegram = lambda cfg, text: None
        sb.cleanup_candidates = lambda cfg, st, t: []
        sb.copy_one = lambda cfg, t, d, dry: self.copied.append(t["hash"]) or (True, d + "/Movie", "5 B", 1.0)

    def tearDown(self):
        sb.STATE_DIR = self._dir
        for k, v in self.saved.items():
            setattr(sb, k, v)

    def state(self, deleted_at):
        with open(os.path.join(sb.STATE_DIR, "state.json"), "w") as fh:
            json.dump({"synced": {"h1": {"path": "/storage/movies/Movie", "size": 5,
                                         "deleted_on_offsite": deleted_at}}}, fh)

    def test_grabbed_again_after_delete_copies_again(self):
        deleted = time.time() - 3 * 86400
        self.state(deleted)
        self.added_on = int(deleted) + 3600        # added an hour after the sync deleted it
        sb.run(sb.Config(self.env), dry=False)
        self.assertEqual(self.copied, ["h1"])
        rec = sb.load_state()["synced"]["h1"]
        self.assertNotIn("deleted_on_offsite", rec)

    def test_still_listed_from_before_the_delete_isnt_copied_again(self):
        deleted = time.time() - 60
        self.state(deleted)
        self.added_on = int(deleted) - 86400       # the same torrent, added before the delete
        sb.run(sb.Config(self.env), dry=False)
        self.assertEqual(self.copied, [])


class FakeMain:
    """qBittorrent's /sync/maindata, one prepared answer per call."""

    def __init__(self, answers):
        self.answers, self.rids, self.logins = list(answers), [], 0

    def login(self):
        self.logins += 1

    def maindata(self, rid):
        self.rids.append(rid)
        a = self.answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return a


class Watch(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.env = os.path.join(self.tmp, "offsite.env")
        with open(self.env, "w") as fh:
            fh.write("OFFSITE_QBIT_URL=x\nOFFSITE_QBIT_USER=u\nOFFSITE_QBIT_PASS=p\n"
                     "OFFSITE_SSH_HOST=h\nOFFSITE_SSH_USER=u\n")
        self.runs = []
        self.w = sb.Watcher(self.env, os.path.join(self.tmp, "state", "lock"), runner=self.runs.append)

    def feed(self, *answers):
        self.w._load()
        self.w.qb = FakeMain(answers)
        return self.w.qb

    def test_runs_once_at_start_then_only_when_a_download_finishes(self):
        qb = self.feed(
            {"rid": 1, "full_update": True, "torrents": {
                "a": {"name": "Old", "progress": 1}, "b": {"name": "New", "progress": 0.4}}},
            {"rid": 2},                                              # nothing changed
            {"rid": 3, "torrents": {"b": {"progress": 0.9}}},        # still downloading
            {"rid": 4, "torrents": {"b": {"progress": 1}}},          # finished
            {"rid": 5})
        self.assertEqual(self.w.step(), 15)
        self.assertEqual(len(self.runs), 1)                          # a first run catches up
        for _ in range(2):
            self.w.step()
        self.assertEqual(len(self.runs), 1)
        self.w.step()
        self.assertEqual(len(self.runs), 2)
        self.w.step()
        self.assertEqual(len(self.runs), 2)
        self.assertEqual(qb.rids, [0, 1, 2, 3, 4])                   # only changes after the first
        self.assertEqual(qb.logins, 1)

    def test_waits_while_another_run_holds_the_lock(self):
        self.feed({"rid": 1, "full_update": True, "torrents": {"a": {"name": "A", "progress": 1}}},
                  {"rid": 2}, {"rid": 3})
        os.makedirs(os.path.dirname(self.w.lock_path))
        with open(self.w.lock_path, "w") as held:
            sb.fcntl.flock(held, sb.fcntl.LOCK_EX | sb.fcntl.LOCK_NB)
            self.w.step()
            self.w.step()
            self.assertEqual(self.runs, [])
        self.w.step()                                                # the timer's run ended
        self.assertEqual(len(self.runs), 1)

    def test_full_update_and_removed_torrents(self):
        self.feed({"rid": 1, "full_update": True, "torrents": {"a": {"progress": 1}}},
                  {"rid": 2, "torrents_removed": ["a"]},
                  {"rid": 3, "full_update": True, "torrents": {"a": {"progress": 1}}})   # same hash, added again
        self.w.step()
        self.w.step()
        self.assertEqual(self.w.rows, {})
        self.assertEqual(self.w.handled, set())
        self.w.step()
        self.assertEqual(len(self.runs), 2)

    def test_offsite_down_waits_longer_and_starts_over(self):
        self.feed({"rid": 7, "full_update": True, "torrents": {}},
                  sb.QbitError("can't reach"), sb.QbitError("can't reach"),
                  {"rid": 1, "full_update": True, "torrents": {}})
        self.w.step()
        first, second = self.w.step(), self.w.step()
        self.assertGreater(first, 15)
        self.assertGreater(second, first)
        self.assertLessEqual(second, 300)
        self.assertEqual(self.w.step(), 15)
        self.assertEqual(self.w.qb.rids, [0, 7, 0, 0])               # a new full list after an error

    def test_a_failing_sync_never_stops_the_watcher(self):
        self.feed({"rid": 1, "full_update": True, "torrents": {"a": {"progress": 1}}})

        def boom(cfg):
            raise RuntimeError("disk full")
        self.w.runner = boom
        self.assertEqual(self.w.step(), 15)

    def test_off_idles_and_new_code_reloads(self):
        with open(self.env, "a") as fh:
            fh.write("OFFSITE_WATCH=off\n")
        self.feed()
        self.assertEqual(self.w.step(), 60)                          # no call to the offsite box
        self.w.code_mtime = -1.0                                     # a deploy changed offsite_sync.py
        self.assertEqual(self.w.step(), sb.RELOAD)

    def test_new_settings_new_session(self):
        self.feed({"rid": 1, "full_update": True, "torrents": {}})
        self.w.step()
        old = self.w.qb
        os.utime(self.env, (time.time() + 5, time.time() + 5))
        self.w._load()
        self.assertIsNot(self.w.qb, old)
        self.assertEqual(self.w.rid, 0)

    def test_watch_settings(self):
        cfg = sb.Config(self.env)
        self.assertTrue(cfg.watch)
        self.assertEqual(cfg.watch_sec, 15)
        with open(self.env, "a") as fh:
            fh.write("OFFSITE_WATCH_SEC=1\n")
        self.assertEqual(sb.Config(self.env).watch_sec, 5)           # never hammer the offsite box


class EnvValue(unittest.TestCase):
    def test_values(self):
        cases = {'"keep, px-hunt"   # mine': "keep, px-hunt", "'a b'": "a b", '"pa#ss"': "pa#ss",
                 "plain   # note": "plain", "plain#hash": "plain#hash", "# nothing": "", '"say "hi""': 'say "hi"',
                 '""': "", "": ""}
        for raw, want in cases.items():
            self.assertEqual(sb.env_value(raw), want, raw)

    def test_read_env_and_config(self):
        with tempfile.NamedTemporaryFile("w", suffix=".env", delete=False) as fh:
            fh.write('OFFSITE_SEED_ONLY="keep,px-hunt"   # mine\nOFFSITE_QBIT_PASS="p#w"\n')
        self.addCleanup(os.remove, fh.name)
        cfg = sb.Config(fh.name)
        self.assertEqual(cfg.seed_only, {"keep", "px-hunt"})
        self.assertEqual(cfg.qbit_pass, "p#w")


class StatusKeepsRunsState(unittest.TestCase):
    def test_save_usage_keeps_what_a_run_saved_meanwhile(self):
        d = tempfile.mkdtemp()
        with unittest.mock.patch.object(sb, "STATE_DIR", d):
            st = sb.load_state()                       # --status reads the state…
            sb.save_state({"synced": {"h1": {"name": "new copy"}}, "usage": {"used": 1, "at": 1}})  # …a run saves
            st["usage"] = {"used": 5, "at": 2}
            sb.save_usage(st["usage"])
            after = sb.load_state()
        self.assertIn("h1", after["synced"])
        self.assertEqual(after["usage"], {"used": 5, "at": 2})


class NumberTypo(unittest.TestCase):
    def test_typo_uses_the_default_and_is_reported(self):
        with tempfile.NamedTemporaryFile("w", suffix=".env", delete=False) as fh:
            fh.write("OFFSITE_PX_MIN_RATIO=1,5\nOFFSITE_QUOTA_GB=2TB\nOFFSITE_COPY_TIMEOUT_MIN=abc\n"
                     "OFFSITE_PX_MAX_AGE_DAYS=45\nOFFSITE_WATCH_SEC=x\n")
        self.addCleanup(os.remove, fh.name)
        cfg = sb.Config(fh.name)                     # before: ValueError, the sync and watcher stopped
        self.assertEqual((cfg.min_ratio, cfg.quota_gb, cfg.copy_timeout, cfg.max_age_days, cfg.watch_sec),
                         (1.0, 1000.0, 360 * 60, 45.0, 15))
        self.assertEqual(len(cfg.bad), 4)
        self.assertTrue(any("OFFSITE_QUOTA_GB" in b for b in cfg.bad))
        with unittest.mock.patch.object(sb, "Qbit", side_effect=sb.QbitError("no")), \
                unittest.mock.patch.object(sb, "ssh_run", return_value=(255, "no")), \
                unittest.mock.patch.object(sb, "STATE_DIR", tempfile.mkdtemp()):
            rows = sb.connectivity(cfg)
        self.assertEqual([r for r in rows if r[1] == "offsite.env"][0][0], False)


class UsageCommand(unittest.TestCase):
    """The offsite box's home can be a symlink: plain du -sb then answers 16 bytes, not the disk used."""

    def _cfg(self, line=""):
        env = os.path.join(tempfile.mkdtemp(), "offsite.env")
        with open(env, "w", encoding="utf-8") as fh:
            fh.write(line + "\n")
        return sb.Config(env)

    def test_default_follows_a_symlinked_home(self):
        self.assertIn("du -sbD", self._cfg().usage_cmd)

    def test_old_default_from_the_example_is_upgraded(self):
        cfg = self._cfg('OFFSITE_USAGE_CMD=du -sb "$HOME" 2>/dev/null | cut -f1')
        self.assertEqual(cfg.usage_cmd, sb.USAGE_CMD)

    def test_own_command_is_kept(self):
        self.assertEqual(self._cfg("OFFSITE_USAGE_CMD=quota -b").usage_cmd, "quota -b")

    def test_du_d_measures_behind_a_symlink(self):
        tmp = tempfile.mkdtemp()
        real = os.path.join(tmp, "real")
        os.mkdir(real)
        with open(os.path.join(real, "f"), "wb") as fh:
            fh.write(b"x" * 100000)
        os.symlink(real, os.path.join(tmp, "home"))
        out = sb.subprocess.run(["sh", "-c", sb.USAGE_CMD], capture_output=True, text=True,
                                env={**os.environ, "HOME": os.path.join(tmp, "home")}).stdout
        self.assertGreaterEqual(int(out.split()[0]), 100000)
if __name__ == "__main__":
    unittest.main()


class ShowFolders(unittest.TestCase):
    """The bot's show grabs land inside the show's own folder: Jellyfin makes one show per top folder,
    so a season pack at the top of the library was a second box for the same show."""
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.env = os.path.join(self.tmp, "offsite.env")
        with open(self.env, "w") as fh:
            fh.write("OFFSITE_QBIT_URL=x\n")
        self.lib = os.path.join(self.tmp, "storage", "shows")
        os.makedirs(self.lib)
        self._root, sb.on_root_drive = sb.on_root_drive, lambda p: False
        sf = sb.showfolders()
        self._aliases, sf.ALIASES_FILE = sf.ALIASES_FILE, os.path.join(self.tmp, "aliases.json")

    def tearDown(self):
        sb.on_root_drive = self._root
        sb.showfolders().ALIASES_FILE = self._aliases

    def _copy(self, name, category="sb-shows", cfg=None):
        before = sb.transfer_cmd

        def fake_transfer(cfg, remote, target, name):
            os.makedirs(os.path.join(target, name), exist_ok=True)
            with open(os.path.join(target, name, "ep.mkv"), "wb") as fh:
                fh.write(b"x" * 10)
            return "rsync", ["true"]
        t = {"hash": "b" * 40, "content_path": f"/home/u/downloads/{name}", "size": 10, "category": category}
        sb.transfer_cmd = fake_transfer
        try:
            return sb.copy_one(cfg or sb.Config(self.env), t, self.lib, False)[:3]
        finally:
            sb.transfer_cmd = before

    def test_season_pack_goes_into_the_existing_show_folder(self):
        os.makedirs(os.path.join(self.lib, "Fauda (2015)", "Season 01"))
        ok, path, msg = self._copy("Fauda.S05.1080p.WEB-DL")
        self.assertTrue(ok, msg)
        self.assertEqual(path, os.path.join(self.lib, "Fauda (2015)", "Season 5"))   # not the release name
        self.assertTrue(os.path.isfile(os.path.join(path, "ep.mkv")))
        self.assertEqual(sorted(os.listdir(self.lib)), ["Fauda (2015)"])
        self.assertEqual(sorted(os.listdir(os.path.join(self.lib, "Fauda (2015)"))), ["Season 01", "Season 5"])

    def test_the_name_jellyfin_misread_becomes_season_1(self):
        name = "Jujutsu Kaisen - Season 01 [2020-2021] COMPLETE 1080p Hybrid ITA BDRip x265 PCM 2.0 Kira [SEV]"
        ok, path, msg = self._copy(name)
        self.assertTrue(ok, msg)
        self.assertEqual(path, os.path.join(self.lib, "Jujutsu Kaisen", "Season 1"))

    def test_a_season_folder_already_there_keeps_the_release_name(self):
        os.makedirs(os.path.join(self.lib, "Fauda (2015)", "Season 05"))     # other episodes, not this torrent's
        ok, path, msg = self._copy("Fauda.S05.1080p.WEB-DL")
        self.assertTrue(ok, msg)
        self.assertEqual(path, os.path.join(self.lib, "Fauda (2015)", "Fauda.S05.1080p.WEB-DL"))
        self.assertEqual(os.listdir(os.path.join(self.lib, "Fauda (2015)", "Season 05")), [])

    def test_one_episode_and_several_seasons_keep_their_names(self):
        for name in ("Fauda.S05E03.1080p.WEB-DL", "Fauda.S01-S03.1080p", "Fauda Seasons 1-3 Complete"):
            ok, path, msg = self._copy(name)
            self.assertTrue(ok, msg)
            self.assertEqual(os.path.basename(path), name, name)

    def test_a_run_that_stopped_before_recording_does_not_copy_twice(self):
        ok, path, _ = self._copy("Fauda.S05.1080p.WEB-DL")
        show = os.path.dirname(path)
        self.assertIn(".offsite-bbbbbbbb", os.listdir(path))                    # whose copy this season folder is
        calls = []
        before = sb.transfer_cmd
        sb.transfer_cmd = lambda *a: calls.append(a) or ("rsync", ["true"])
        try:
            t = {"hash": "b" * 40, "content_path": "/home/u/downloads/Fauda.S05.1080p.WEB-DL", "size": 10,
                 "category": "sb-shows"}
            ok2, path2, msg2, _ = sb.copy_one(sb.Config(self.env), t, self.lib, False)
        finally:
            sb.transfer_cmd = before
        self.assertTrue(ok2, msg2)
        self.assertEqual(path2, path)
        self.assertIn("already on the Pi", msg2)
        self.assertEqual(calls, [])                                             # nothing copied again
        self.assertEqual(os.listdir(show), ["Season 5"])

    def test_another_torrents_season_folder_is_not_taken_for_ours(self):
        self._copy("Fauda.S05.1080p.WEB-DL")
        before = sb.transfer_cmd

        def fake_transfer(cfg, remote, target, name):
            os.makedirs(os.path.join(target, name), exist_ok=True)
            with open(os.path.join(target, name, "other.mkv"), "wb") as fh:
                fh.write(b"y" * 10)
            return "rsync", ["true"]
        sb.transfer_cmd = fake_transfer
        try:
            t = {"hash": "c" * 40, "content_path": "/home/u/downloads/Fauda.S05.2160p.REMUX", "size": 10,
                 "category": "sb-shows"}
            ok, path, msg, _ = sb.copy_one(sb.Config(self.env), t, self.lib, False)
        finally:
            sb.transfer_cmd = before
        self.assertTrue(ok, msg)
        self.assertEqual(os.path.basename(path), "Fauda.S05.2160p.REMUX")         # the season folder is the first one's

    def test_new_show_gets_a_clean_folder(self):
        ok, path, msg = self._copy("Jujutsu.Kaisen.S02.1080p.NF.WEB-DL")
        self.assertTrue(ok, msg)
        self.assertEqual(path, os.path.join(self.lib, "Jujutsu Kaisen", "Season 2"))

    def test_a_season_pack_folder_is_never_taken_for_the_show_folder(self):
        os.makedirs(os.path.join(self.lib, "Lioness.S01.1080p"))
        ok, path, _ = self._copy("Lioness.S02.1080p")
        self.assertEqual(path, os.path.join(self.lib, "Lioness", "Season 2"))

    def test_a_join_in_clean_is_followed(self):
        os.makedirs(os.path.join(self.lib, "Special Ops - Lioness (2023)"))
        sb.showfolders().save_aliases({"lioness": "Special Ops - Lioness (2023)"})
        ok, path, _ = self._copy("Lioness.S03.2160p")
        self.assertEqual(path, os.path.join(self.lib, "Special Ops - Lioness (2023)", "Season 3"))

    def test_other_categories_and_off_stay_at_the_top(self):
        ok, path, _ = self._copy("Some.Show.S01.720p", category="px")
        self.assertEqual(path, os.path.join(self.lib, "Some.Show.S01.720p"))
        with open(self.env, "a") as fh:
            fh.write("OFFSITE_SHOW_FOLDERS=off\n")
        cfg = sb.Config(self.env)
        self.assertEqual(cfg.show_folders, set())
        t = {"category": "sb-shows"}
        self.assertEqual(sb.show_folder(cfg, t, self.lib, "Other.S01"), "")

    def test_a_copy_already_at_the_top_is_finished_where_it_is(self):
        os.makedirs(os.path.join(self.lib, "Fauda (2015)"))
        os.makedirs(os.path.join(self.lib, "Fauda.S04.720p"))   # an older copy, updated in place
        ok, path, _ = self._copy("Fauda.S04.720p")
        self.assertEqual(path, os.path.join(self.lib, "Fauda.S04.720p"))


class OnlyVideo(unittest.TestCase):
    """2026-12-25: "Dexter S02E09" was a 1 GB .exe and a 4-minute clip, and it was copied into the library."""

    def cfg(self, extra=""):
        env = os.path.join(tempfile.mkdtemp(), "offsite.env")
        with open(env, "w") as fh:
            fh.write("OFFSITE_QBIT_URL=x\nOFFSITE_SSH_HOST=h\nOFFSITE_SSH_USER=u\n" + extra)
        return sb.Config(env)

    def t(self, cat="sb-shows", name="Rel"):
        return {"hash": "h", "name": name, "category": cat, "content_path": f"/d/{name}", "size": 100}

    def f(self, *names, size=1000):
        return [{"name": f"Rel/{n}", "size": size} for n in names]

    def test_a_program_refuses_the_whole_torrent(self):
        fake = self.f("Rel.exe", "readme/readme.mkv")
        for cat in ("sb-shows", "tv-sonarr", "px-movies", "bkx", "sb-audiobooks", ""):
            self.assertIn("program (Rel.exe)", sb.refusal(self.cfg(), self.t(cat), fake), cat)

    def test_a_program_picked_by_hand_is_copied(self):
        """The filter is for what the bot fetches by itself; the owner downloads programs too."""
        app = self.f("setup.exe", "readme.txt")
        for cat in ("sb-other", "PX"):
            self.assertEqual(sb.refusal(self.cfg(), self.t(cat), app), "")
            self.assertIsNone(sb.files_to_copy(self.cfg(), self.t(cat), app))
        self.assertIn("program", sb.refusal(self.cfg("OFFSITE_PROGRAMS_OK=off\n"), self.t("sb-other"), app))
        # a movie or show category stays guarded, even when listed by mistake
        self.assertIn("program", sb.refusal(self.cfg("OFFSITE_PROGRAMS_OK=sb-shows\n"), self.t("sb-shows"), app))

    def test_a_program_the_offsite_skipped_still_counts(self):
        fake = [{"name": "Rel/a.mkv", "size": 5, "priority": 1}, {"name": "Rel/Setup.SCR", "size": 9, "priority": 0}]
        self.assertIn("Setup.SCR", sb.refusal(self.cfg(), self.t(), fake))

    def test_a_show_without_video_is_refused_an_audiobook_is_not(self):
        self.assertIn("no video", sb.refusal(self.cfg(), self.t(), self.f("a.txt", "b.jpg")))
        self.assertEqual(sb.refusal(self.cfg(), self.t("bkx"), self.f("book.m4b", "cover.jpg")), "")

    def test_only_a_sample_is_refused_not_recorded_as_copied(self):
        """The sample is left out of the copy, so nothing would reach the Pi and it would still count as synced."""
        self.assertIn("only a sample", sb.refusal(self.cfg(), self.t(), self.f("Sample/e-sample.mkv", "e.nfo")))
        self.assertIn("only a sample", sb.refusal(self.cfg(), self.t(), self.f("e-sample.mkv", "en.srt", "e.nfo")))
        skipped = [{"name": "Rel/e.mkv", "size": 5, "priority": 0}, {"name": "Rel/en.srt", "size": 1, "priority": 1},
                   {"name": "Rel/e.nfo", "size": 1, "priority": 1}]
        self.assertIn("weren't downloaded", sb.refusal(self.cfg(), self.t(), skipped))

    def test_real_releases_pass(self):
        for files in (self.f("e.mkv", "e.nfo"), self.f("e.rar", "e.r00", "e.sfv"), self.f("e.zip"), [{"name": "e.mkv", "size": 1}]):
            self.assertEqual(sb.refusal(self.cfg(), self.t(), files), "")

    def test_only_video_subtitles_and_archives_are_copied(self):
        files = self.f("e.mkv", "Subs/en.srt", "e.nfo", "cover.png", "song.flac", "x.zip", "e.r01", "Sample/e-sample.mkv")
        got = [x["path"] for x in sb.files_to_copy(self.cfg(), self.t(), files)]
        self.assertEqual(got, ["e.mkv", "Subs/en.srt", "x.zip", "e.r01"])

    def test_a_film_called_sample_is_kept(self):
        files = self.f("Sample.People.mkv", size=2_000_000_000) + self.f("a.nfo")
        self.assertEqual([x["path"] for x in sb.files_to_copy(self.cfg(), self.t(), files)], ["Sample.People.mkv"])

    def test_nothing_to_leave_out_copies_as_before(self):
        self.assertIsNone(sb.files_to_copy(self.cfg(), self.t(), self.f("a.mkv", "b.mkv")))
        self.assertIsNone(sb.files_to_copy(self.cfg(), self.t(name="e.mkv"), [{"name": "e.mkv", "size": 1}]))
        self.assertIsNone(sb.files_to_copy(self.cfg(), self.t("bkx"), self.f("a.mp3", "b.jpg")))
        self.assertIsNone(sb.files_to_copy(self.cfg("OFFSITE_VIDEO_ONLY=off\n"), self.t(), self.f("a.mkv", "b.nfo")))

    def test_one_episode_never_gets_a_season_folder(self):
        """season_folder has its own list of video types; the lists here must not take its name."""
        class SF:
            @staticmethod
            def __getattr__(name): raise AssertionError(f"asked for {name}: a single video ends before that")
        with unittest.mock.patch.object(sb, "showfolders", lambda: SF()):
            for name in ("Show.S01E01.mkv", "Show.S01E01.MP4"):
                self.assertEqual(sb.season_folder({"hash": "h", "name": name}, "/x", name), "")

    def test_the_copy_gets_the_list(self):
        cfg = self.cfg("OFFSITE_TRANSFER=rsync\n")
        cmd = sb.transfer_cmd(cfg, "/d/Rel", "/in", "Rel", "/tmp/list")[1]
        self.assertEqual(cmd[-3:], ["--files-from=/tmp/list", "u@h:/d/Rel/", "/in/Rel/"])
        self.assertNotIn("--files-from", " ".join(sb.transfer_cmd(cfg, "/d/Rel", "/in", "Rel")[1]))

    def test_a_refused_one_is_stopped_told_once_and_never_copied(self):
        fake, sent, stopped, copied, cat, started = self.f("Rel.exe"), [], [], [], ["sb-shows"], []

        class Q:
            def __init__(s, cfg): pass
            def login(s): pass
            def torrents(s): return [{**OnlyVideo.t(self, cat[0]), "progress": 1}]
            def files(s, h): return fake
            def stop(s, hs): stopped.extend(hs)
            def start(s, hs): started.extend(hs)
            def add_tag(s, h, tag): copied.append(h)
        with unittest.mock.patch.multiple(sb, Qbit=Q, STATE_DIR=tempfile.mkdtemp(), telegram=lambda cfg, text: sent.append(text),
                                 dest_for=lambda cfg, t: "/x", copy_one=lambda *a: copied.append(a) or (False, "", "stop here", 0),
                                 cleanup_candidates=lambda *a: [], public_seeding=lambda *a: [],
                                 quota_check=lambda *a: None, rescan_libraries=lambda: []):
            for _ in range(2):
                sb.run(self.cfg("OFFSITE_PUBLIC_DELETE=off\n"), dry=False)
            self.assertEqual((stopped, copied), (["h"], []))
            told = [m for m in sent if "Not copied to the Pi" in m]
            self.assertEqual(len(told), 1)
            self.assertIn("Set its category to px", told[0])
            cat[0] = "sb-other"             # the owner wants it anyway
            self.assertEqual(started, [])
            sb.run(self.cfg("OFFSITE_PUBLIC_DELETE=off\n"), dry=False)
            self.assertEqual(sb.load_state().get("refused", {}), {})
        self.assertEqual(len(copied), 1)
        self.assertEqual(started, ["h"])    # stopped when refused: seeds again (PrivIndex hit and run)


class FakeQueue(BaseHTTPRequestHandler):
    rows: list = []
    calls: list = []
    fail = False

    def do_GET(self):
        FakeQueue.calls.append(("GET", self.path, None))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps({"records": FakeQueue.rows}).encode())

    def do_DELETE(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        FakeQueue.calls.append(("DELETE", self.path, body))
        self.send_response(500 if FakeQueue.fail else 200)
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *a):
        pass


class FailRefusedFakes(unittest.TestCase):
    """2026-12-25: Sonarr grabbed a fake Dexter episode (a .exe). Once the sync refuses a grab of theirs,
    Sonarr/Radarr blocklist it and search again, without anyone doing it by hand."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.srv = local_server(HTTPServer, FakeQueue)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        FakeQueue.calls, FakeQueue.fail = [], False
        FakeQueue.rows = [{"id": 7, "downloadId": "ABC"}, {"id": 8, "downloadId": "ABC"},
                          {"id": 9, "downloadId": "OTHER"}]
        bot = os.path.join(self.tmp, "bot.env")
        with open(bot, "w") as fh:
            fh.write(f"SONARR_URL=http://127.0.0.1:{self.srv.server_port}\nSONARR_API_KEY=k1\n")
        self._bot, sb.BOT_ENV = sb.BOT_ENV, bot
        self.addCleanup(setattr, sb, "BOT_ENV", self._bot)
        self.addCleanup(self.srv.shutdown)

    def cfg(self, extra=""):
        env = os.path.join(self.tmp, "offsite.env")
        with open(env, "w") as fh:
            fh.write(f"OFFSITE_QBIT_URL=x\nOFFSITE_ARR_APPDATA={self.tmp}/appdata\n" + extra)
        return sb.Config(env)

    def test_each_queue_row_of_the_grab_is_blocklisted_and_left_in_qbittorrent(self):
        note = sb.arr_fail(self.cfg(), {"hash": "abc", "name": "Dexter.S02E09", "category": "tv-sonarr"})
        self.assertIn("blocklisted", note)
        method, path, body = FakeQueue.calls[-1]
        self.assertEqual((method, body), ("DELETE", {"ids": [7, 8]}))     # a season pack: every row, no other
        self.assertIn("blocklist=true", path)
        self.assertIn("removeFromClient=false", path)
        self.assertIn("skipRedownload=false", path)                      # it searches again

    def test_not_theirs_or_switched_off_is_never_touched(self):
        for t, extra in (({"hash": "abc", "category": "sb-shows"}, ""),    # the bot's own grab
                         ({"hash": "abc", "category": "tv-sonarr"}, "OFFSITE_ARR_FAIL_FAKES=off\n")):
            self.assertEqual(sb.arr_fail(self.cfg(extra), t), "")
        self.assertEqual(FakeQueue.calls, [])

    def test_gone_from_the_queue_or_an_error_is_said_and_nothing_breaks(self):
        FakeQueue.rows = []
        self.assertIn("not in its queue", sb.arr_fail(self.cfg(), {"hash": "abc", "category": "tv-sonarr"}))
        self.assertNotIn("DELETE", [c[0] for c in FakeQueue.calls])
        FakeQueue.rows, FakeQueue.fail = [{"id": 7, "downloadId": "ABC"}], True
        self.assertIn("couldn't mark it as failed", sb.arr_fail(self.cfg(), {"hash": "abc", "category": "tv-sonarr"}))

    def test_only_a_refused_grab_is_marked_and_only_once(self):
        fake, sent, failed = [{"name": "Rel/Rel.exe", "size": 9}], [], []
        good = [{"name": "Rel/Rel.mkv", "size": 9}]
        files = {"abc": fake, "def": good}

        class Q:
            def __init__(s, cfg): pass
            def login(s): pass
            def torrents(s): return [{"hash": h, "name": "Rel", "category": "tv-sonarr", "content_path": "/d/Rel",
                                      "size": 9, "progress": 1} for h in ("abc", "def")]
            def files(s, h): return files[h]
            def stop(s, hs): pass
            def add_tag(s, h, tag): pass
        with unittest.mock.patch.multiple(sb, Qbit=Q, STATE_DIR=tempfile.mkdtemp(),
                                          telegram=lambda cfg, text: sent.append(text),
                                          arr_fail=lambda cfg, t: failed.append(t["hash"]) or "Sonarr blocklisted it",
                                          dest_for=lambda cfg, t: "/x", copy_one=lambda *a: (False, "", "stop", 0),
                                          cleanup_candidates=lambda *a: [], public_seeding=lambda *a: [],
                                          quota_check=lambda *a: None, rescan_libraries=lambda: []):
            sb.run(self.cfg("OFFSITE_PUBLIC_DELETE=off\n"), dry=True)     # a dry run tells no one
            self.assertEqual(failed, [])
            for _ in range(2):
                sb.run(self.cfg("OFFSITE_PUBLIC_DELETE=off\n"), dry=False)
        self.assertEqual(failed, ["abc"])                                 # the fake, once; never the real one
        told = [m for m in sent if "Not copied" in m]
        self.assertEqual(len(told), 1)
        self.assertIn("Sonarr blocklisted it", told[0])


class Unpack(unittest.TestCase):
    """A scene release arrives as name.rar + .r00 … with only a sample video: Sonarr/Radarr never
    import that. The sync unpacks it on the Pi once the whole set is there."""

    WRITE = 'for a in "$@"; do case "$a" in -o*) d="${a#-o}";; esac; done\nprintf video > "$d/show.s02e02.mkv"\n'

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        env = os.path.join(self.tmp, "offsite.env")
        with open(env, "w") as fh:
            fh.write("OFFSITE_QBIT_URL=x\n")
        self.cfg = sb.Config(env)
        self.rel = os.path.join(self.tmp, "Show.S02E02.1080p.BluRay.x264-GRP")
        for sub in ("Sample", "Subs", "Proof"):
            os.makedirs(os.path.join(self.rel, sub))
        self.put("show.s02e02.rar", b"R" * 50)
        for i in range(3):
            self.put(f"show.s02e02.r{i:02d}", b"R" * 50)
        self.put("Sample/show.s02e02.sample.mkv", b"s" * 10)
        self.put("Subs/show.s02e02.subs.rar", b"x")
        self.put("show.s02e02.nfo", b"n")
        self.bin = os.path.join(self.tmp, "bin")
        os.mkdir(self.bin)

    def put(self, rel, data):
        with open(os.path.join(self.rel, rel), "wb") as fh:
            fh.write(data)

    def tool(self, name, body):
        """A stand-in for 7z / unrar: a shell script, and the only archive tool the sync finds."""
        path = os.path.join(self.bin, name)
        with open(path, "w") as fh:
            fh.write("#!/bin/sh\n" + body)
        os.chmod(path, 0o755)
        real = sb.shutil.which
        return unittest.mock.patch.object(
            sb.shutil, "which", lambda t: path if t == name else (real(t) if t in ("nice", "ionice") else None))

    def test_finds_the_first_volume_only_where_no_video_is(self):
        self.assertEqual(sb.packed_sets(self.rel), [os.path.join(self.rel, "show.s02e02.rar")])
        self.put("show.s02e02.mkv", b"v")                      # unpacked already (or never packed)
        self.assertEqual(sb.packed_sets(self.rel), [])
        self.assertEqual(sb.packed_sets(os.path.join(self.rel, "show.s02e02.nfo")), [])   # a single file

    def test_part_volumes(self):
        for name, first in (("a.rar", True), ("a.part1.rar", True), ("a.part01.rar", True), ("a.part001.rar", True),
                            ("a.part2.rar", False), ("a.part02.rar", False), ("a.part10.rar", False),
                            ("a.part11.rar", False), ("a.r00", False), ("a.mkv", False)):
            self.assertEqual(sb.first_volume(name), first, name)

    def test_unpacks_next_to_the_archive_and_keeps_it(self):
        with self.tool("7z", self.WRITE):
            self.assertEqual(sb.unpack(self.cfg, self.rel), (1, []))
        self.assertTrue(os.path.exists(os.path.join(self.rel, "show.s02e02.mkv")))
        self.assertTrue(os.path.exists(os.path.join(self.rel, "show.s02e02.rar")))     # still the torrent's size
        self.assertGreaterEqual(sb.local_size(self.rel), 200)
        with self.tool("7z", "exit 9\n"):                       # a second look finds nothing to do
            self.assertEqual(sb.unpack(self.cfg, self.rel), (0, []))

    def test_a_failed_unpack_removes_what_it_wrote_and_says_why(self):
        with self.tool("7z", self.WRITE + 'echo "ERROR: Data Error" >&2\nexit 2\n'):
            n, problems = sb.unpack(self.cfg, self.rel)
        self.assertEqual(n, 0)
        self.assertIn("Data Error", problems[0])
        self.assertFalse(os.path.exists(os.path.join(self.rel, "show.s02e02.mkv")))    # no half a video
        self.assertTrue(os.path.exists(os.path.join(self.rel, "show.s02e02.rar")))
        self.assertTrue(os.path.exists(os.path.join(self.rel, "Sample", "show.s02e02.sample.mkv")))

    def test_an_archive_without_a_video_is_reported(self):
        body = 'for a in "$@"; do case "$a" in -o*) d="${a#-o}";; esac; done\nprintf x > "$d/readme.txt"\n'
        with self.tool("7z", body):
            n, problems = sb.unpack(self.cfg, self.rel)
        self.assertEqual(n, 0)
        self.assertIn("no video inside", problems[0])
        self.assertFalse(os.path.exists(os.path.join(self.rel, "readme.txt")))

    def test_no_tool_no_room_and_off(self):
        with unittest.mock.patch.object(sb.shutil, "which", lambda t: None):
            self.assertIn("sudo apt install 7zip", sb.unpack(self.cfg, self.rel)[1][0])
        usage = unittest.mock.patch.object(sb.shutil, "disk_usage", lambda p: mock_usage(free=100))
        with self.tool("7z", self.WRITE), usage:
            n, problems = sb.unpack(self.cfg, self.rel)
        self.assertEqual(n, 0)
        self.assertIn("no room to unpack", problems[0])
        self.cfg.unpack = False
        with self.tool("7z", self.WRITE):
            self.assertEqual(sb.unpack(self.cfg, self.rel), (0, []))
        self.assertFalse(os.path.exists(os.path.join(self.rel, "show.s02e02.mkv")))

    def test_a_slow_unpack_is_stopped_and_cleaned_up(self):
        self.cfg.unpack_timeout = 1
        with self.tool("7z", self.WRITE + "exec sleep 20\n"):
            n, problems = sb.unpack(self.cfg, self.rel)
        self.assertEqual(n, 0)
        self.assertIn("took over", problems[0])
        self.assertFalse(os.path.exists(os.path.join(self.rel, "show.s02e02.mkv")))

    def test_commands(self):
        first = os.path.join(self.rel, "show.s02e02.rar")
        seven = sb.unpack_cmd(first, "/usr/bin/7z")
        self.assertEqual(seven[seven.index("/usr/bin/7z"):],
                         ["/usr/bin/7z", "x", "-y", "-bso0", "-bsp0", "-p", f"-o{self.rel}", first])
        self.assertEqual(seven[:3], ["nice", "-n", "15"])
        unrar = sb.unpack_cmd(first, "/usr/bin/unrar")
        self.assertEqual(unrar[unrar.index("/usr/bin/unrar"):],
                         ["/usr/bin/unrar", "x", "-o+", "-inul", "-p-", first, self.rel + os.sep])

    def test_setting(self):
        self.assertTrue(self.cfg.unpack)
        self.assertEqual(self.cfg.unpack_timeout, 3600)
        env = os.path.join(self.tmp, "off.env")
        with open(env, "w") as fh:
            fh.write("OFFSITE_UNPACK=off\nOFFSITE_UNPACK_TIMEOUT_MIN=5\n")
        cfg = sb.Config(env)
        self.assertEqual((cfg.unpack, cfg.unpack_timeout), (False, 300))


def mock_usage(free):
    import collections
    return collections.namedtuple("usage", "total used free")(10 ** 12, 0, free)


class UnpackInARun(NoEarlyScan):
    """In a run: unpacked after the copy and before Sonarr is told, and a failed unpack is a
    problem you hear about, not a lost copy."""

    def test_sonarr_import_skips_the_early_scan(self):   # the parent's two tests are not repeated here
        pass

    def test_other_copies_still_scan(self):
        pass

    def test_unpacked_before_the_import_is_asked(self):
        self.cat = "tv-sonarr"
        order = []
        saved = sb.unpack
        sb.unpack = lambda cfg, p: (order.append("unpack"), (1, []))[1]
        sb.arr_import = lambda cfg, t, p: (order.append("import"), "Sonarr importing")[1]
        try:
            sb.run(self.cfg, dry=False)
        finally:
            sb.unpack = saved
        self.assertEqual(order, ["unpack", "import"])
        self.assertIn("unpacked", self.sent[0])

    def test_failed_unpack_is_reported_and_the_copy_still_counts(self):
        self.cat = "tv-sonarr"
        saved = sb.unpack
        sb.unpack = lambda cfg, p: (0, ["show.rar: not unpacked, 7z failed (Data Error)"])
        sb.arr_import = lambda cfg, t, p: "Sonarr importing"
        try:
            sb.run(self.cfg, dry=False)
        finally:
            sb.unpack = saved
        self.assertIn("h1", sb.load_state()["synced"])
        self.assertTrue(any("not unpacked" in m for m in self.sent), self.sent)
