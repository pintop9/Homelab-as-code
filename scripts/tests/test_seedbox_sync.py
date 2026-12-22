"""Tests for scripts/seedbox/seedbox_sync.py: Sonarr/Radarr import after a copy, and clean-up
of grabs they moved away (no seedbox, Sonarr or Radarr needed: a local fake HTTP server)."""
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
spec = importlib.util.spec_from_file_location("seedbox_sync",
                                              os.path.join(HERE, "..", "seedbox", "seedbox_sync.py"))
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
        env = os.path.join(self.tmp, "seedbox.env")
        with open(env, "w") as fh:
            fh.write(f"SEEDBOX_QBIT_URL=x\nSEEDBOX_ARR_APPDATA={self.tmp}/appdata\n")
        self.cfg = sb.Config(env)

    def tearDown(self):
        sb.BOT_ENV = self._bot
        self.srv.shutdown()

    def test_defaults_route_arr_categories_to_staging(self):
        # inside the libraries Sonarr/Radarr import into, so their import is a rename
        self.assertEqual(self.cfg.dest["tv-sonarr"], "/storage/shows/.seedbox-tv-sonarr")
        self.assertEqual(self.cfg.dest["radarr"], "/storage/movies/.seedbox-radarr")
        self.assertEqual(self.cfg.dest["sb-shows"], "/storage/shows")
        self.assertEqual(self.cfg.arr, {"tv-sonarr": "sonarr", "radarr": "radarr"})

    def test_path_is_translated_for_the_container(self):
        # the library mounts (/shows, /movies), the same mount their root folders are on
        self.assertEqual(sb.arr_path(self.cfg, "/storage/shows/.seedbox-tv-sonarr/A"),
                         "/shows/.seedbox-tv-sonarr/A")
        self.assertEqual(sb.arr_path(self.cfg, "/storage/movies/.seedbox-radarr/M"),
                         "/movies/.seedbox-radarr/M")
        # older setups that still stage in /mnt/HDD/downloads keep working
        self.assertEqual(sb.arr_path(self.cfg, "/mnt/HDD/downloads/seedbox/tv-sonarr/A"),
                         "/downloads/seedbox/tv-sonarr/A")
        self.assertEqual(sb.arr_path(self.cfg, "/storage/showsX/A"), "/storage/showsX/A")
        self.assertEqual(sb.arr_path(self.cfg, "/elsewhere/A"), "/elsewhere/A")

    def test_an_old_single_pair_map_still_gets_the_library_mounts(self):
        # seedbox.env files made from the old template set only /mnt/HDD/downloads:/downloads
        env = os.path.join(self.tmp, "old.env")
        with open(env, "w") as fh:
            fh.write("SEEDBOX_QBIT_URL=x\nSEEDBOX_ARR_PATH_MAP=/mnt/HDD/downloads:/downloads\n")
        cfg = sb.Config(env)
        self.assertEqual(sb.arr_path(cfg, "/storage/shows/.seedbox-tv-sonarr/A"), "/shows/.seedbox-tv-sonarr/A")
        self.assertEqual(sb.arr_path(cfg, "/mnt/HDD/downloads/x"), "/downloads/x")

    def test_a_pair_you_set_wins_and_the_longest_match_is_used(self):
        env = os.path.join(self.tmp, "mine.env")
        with open(env, "w") as fh:
            fh.write("SEEDBOX_QBIT_URL=x\nSEEDBOX_ARR_PATH_MAP=/storage/shows:/tv, /storage/shows/.x:/stage/\n")
        cfg = sb.Config(env)
        self.assertEqual(sb.arr_path(cfg, "/storage/shows/A"), "/tv/A")
        self.assertEqual(sb.arr_path(cfg, "/storage/shows/.x/A"), "/stage/A")
        self.assertEqual(sb.arr_path(cfg, "/storage/movies/M"), "/movies/M")

    def test_sonarr_is_asked_to_import_with_the_hash(self):
        note = sb.arr_import(self.cfg, {"hash": "abc1", "category": "tv-sonarr"},
                             "/storage/shows/.seedbox-tv-sonarr/Show.S01E01")
        self.assertEqual(note, "Sonarr importing")
        path, key, body = FakeArr.calls[-1]
        self.assertEqual((path, key), ("/api/v3/command", "k1"))
        self.assertEqual(body, {"name": "DownloadedEpisodesScan",
                                "path": "/shows/.seedbox-tv-sonarr/Show.S01E01",
                                "downloadClientId": "ABC1", "importMode": "Move"})

    def test_radarr_key_from_config_xml(self):
        os.makedirs(os.path.join(self.tmp, "appdata", "radarr", "config"))
        with open(os.path.join(self.tmp, "appdata", "radarr", "config", "config.xml"), "w") as fh:
            fh.write("<Config><ApiKey>rk</ApiKey></Config>")
        self.assertEqual(sb.arr_api_key(self.cfg, "radarr"), "rk")

    def test_other_categories_are_left_alone(self):
        self.assertEqual(sb.arr_import(self.cfg, {"hash": "a", "category": "pt-movies"}, "/x"), "")
        self.assertEqual(FakeArr.calls, [])

    def test_unreachable_app_is_not_an_import(self):
        self.cfg.arr_appdata = os.path.join(self.tmp, "none")
        with open(sb.BOT_ENV, "w") as fh:
            fh.write("RADARR_URL=http://127.0.0.1:9\nRADARR_API_KEY=x\n")
        note = sb.arr_import(self.cfg, {"hash": "a", "category": "radarr"}, "/mnt/HDD/downloads/seedbox/radarr/M")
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
        env = os.path.join(tempfile.mkdtemp(), "seedbox.env")
        with open(env, "w") as fh:
            fh.write("SEEDBOX_QBIT_URL=x\n")
        self.cfg = sb.Config(env)
        now = time.time()
        self.t = {"hash": "h1", "category": "tv-sonarr", "tracker": "https://tracker.privtracker.example/a",
                  "tags": "synced", "size": 10, "seeding_time": 11 * sb.DAY, "ratio": 0.2,
                  "added_on": now - 40 * sb.DAY}

    def test_privtracker_grab_imported_by_sonarr_can_be_cleaned(self):
        st = {"synced": {"h1": {"path": "/gone/after/import", "arr_import": True}}, "notified": {}}
        self.assertEqual(sb.kind(self.t), "pt")
        self.assertEqual(len(sb.cleanup_candidates(self.cfg, st, [self.t])), 1)

    def test_missing_copy_without_import_keeps_seeding(self):
        st = {"synced": {"h1": {"path": "/gone", "arr_import": False}}, "notified": {}}
        self.assertEqual(sb.cleanup_candidates(self.cfg, st, [self.t]), [])

    def test_hit_and_run_still_applies(self):
        self.t["seeding_time"] = 2 * sb.DAY
        st = {"synced": {"h1": {"path": "/gone", "arr_import": True}}, "notified": {}}
        self.assertEqual(sb.cleanup_candidates(self.cfg, st, [self.t]), [])


class SeedOnly(unittest.TestCase):
    """The bot's 🏹 Hunt grabs (category pt-hunt) only seed: never copied to the Pi, cleaned up by
    the PT rules minus the Pi copy."""

    def setUp(self):
        env = os.path.join(tempfile.mkdtemp(), "seedbox.env")
        with open(env, "w") as fh:
            # his real file sets SEEDBOX_DEST with a pt: catch-all: seed-only must still win
            fh.write("SEEDBOX_QBIT_URL=x\nSEEDBOX_DEST=pt:/mnt/HDD/downloads/seedbox\n")
        self.cfg = sb.Config(env)
        now = time.time()
        self.t = {"hash": "h9", "name": "Hunt.Release", "category": "pt-hunt", "progress": 1,
                  "tracker": "https://tracker.privtracker.example/a", "tags": "", "size": 10,
                  "seeding_time": 11 * sb.DAY, "ratio": 0.4, "added_on": now - 40 * sb.DAY}

    def test_default_categories(self):
        self.assertEqual(self.cfg.seed_only, {"pt-hunt", "seed"})
        self.assertTrue(sb.seed_only(self.cfg, self.t))

    def test_never_copied_to_the_pi(self):
        self.assertEqual(sb.dest_for(self.cfg, self.t), "")
        self.assertEqual(sb.dest_for(self.cfg, dict(self.t, category="pt-movies")), "/mnt/HDD/downloads/seedbox")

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
        with unittest.mock.patch.object(sb, "seedbox_used_pct", return_value=50.0):
            self.assertEqual(sb.cleanup_candidates(self.cfg, st, [young]), [])

    def test_can_be_switched_off(self):
        env = os.path.join(tempfile.mkdtemp(), "seedbox.env")
        with open(env, "w") as fh:
            fh.write("SEEDBOX_QBIT_URL=x\nSEEDBOX_SEED_ONLY=off\n")
        self.assertEqual(sb.Config(env).seed_only, set())

    def test_run_copies_nothing_and_says_nothing(self):
        saved = {k: getattr(sb, k) for k in ("Qbit", "copy_one", "telegram", "STATE_DIR", "seedbox_used_pct")}
        sb.seedbox_used_pct = lambda cfg, st: 10.0
        sb.STATE_DIR = tempfile.mkdtemp()
        copies, sent = [], []
        t = dict(self.t, added_on=time.time())

        class Q:
            def __init__(s, cfg): pass
            def login(s): pass
            def torrents(s): return [t]
            def add_tag(s, h, tag): pass
        sb.Qbit = Q
        sb.copy_one = lambda *a: copies.append(a) or (True, "/x", "")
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
    """Only PrivTracker and BookTracker torrents keep seeding on the seedbox."""
    BASE = {"progress": 1, "state": "uploading", "category": "radarr",
            "tracker": "udp://open.example:1337/announce", "magnet_uri": ""}

    def pick(self, **kw):
        t = dict(self.BASE, hash="a" * 40, name="x", **kw)
        return [x["hash"] for x in sb.public_seeding([t])]

    def test_public_finished_torrent_is_stopped(self):
        self.assertEqual(self.pick(), ["a" * 40])
        self.assertEqual(self.pick(state="stalledUP", category="sb-movies"), ["a" * 40])

    def test_private_trackers_keep_seeding(self):
        self.assertEqual(self.pick(tracker="https://tracker.privtracker.example/a/k/announce"), [])
        self.assertEqual(self.pick(tracker="https://tracker.privtracker-cdn.example/a/k/announce"), [])
        self.assertEqual(self.pick(tracker="https://t.booktracker.example/tracker.php/k/announce"), [])
        self.assertEqual(self.pick(category="pt-movies"), [])
        self.assertEqual(self.pick(category="bkt"), [])

    def test_when_in_doubt_it_keeps_seeding(self):
        self.assertEqual(self.pick(tracker=""), [])               # tracker not known yet
        self.assertEqual(self.pick(private=True), [])             # qBittorrent 5 says private
        self.assertEqual(self.pick(magnet_uri="magnet:?xt=urn:btih:a&tr=https%3A%2F%2Ftracker.privtracker.example"), [])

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

    def test_on_by_default(self):
        env = os.path.join(tempfile.mkdtemp(), "seedbox.env")
        with open(env, "w") as fh:
            fh.write("SEEDBOX_QBIT_URL=x\n")
        self.assertTrue(sb.Config(env).stop_public)
        with open(env, "w") as fh:
            fh.write("SEEDBOX_QBIT_URL=x\nSEEDBOX_STOP_PUBLIC=off\n")
        self.assertFalse(sb.Config(env).stop_public)


class Incoming(unittest.TestCase):
    """New copies wait outside the library, so Plex and Jellyfin never list half a folder."""
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.env = os.path.join(self.tmp, "seedbox.env")
        with open(self.env, "w") as fh:
            fh.write("SEEDBOX_QBIT_URL=x\n")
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
                                                           "size": 1}, lib, False)
        finally:
            sb.transfer_cmd = before
        self.assertFalse(ok)
        self.assertIn("SD card", msg)
        self.assertEqual(ran, [])
        self.assertEqual(os.listdir(lib), [])
        with open(self.env, "a") as fh:
            fh.write("SEEDBOX_SD_GUARD=off\n")
        self.assertFalse(sb.Config(self.env).sd_guard)

    def test_root_drive_check_walks_up_to_a_folder_that_exists(self):
        sb.on_root_drive = self._root
        self.assertTrue(sb.on_root_drive("/"))
        self.assertTrue(sb.on_root_drive("/no/such/folder/anywhere"))

    def test_next_to_the_library_by_default(self):
        cfg = sb.Config(self.env)
        # hidden inside the destination by default: same drive, never the SD card behind /storage
        self.assertEqual(sb.incoming_dir(cfg, "/storage/shows"), "/storage/shows/.seedbox-incoming")
        self.assertEqual(sb.incoming_dir(cfg, "/storage/movies/"), "/storage/movies/.seedbox-incoming")
        with open(self.env, "a") as fh:
            fh.write("SEEDBOX_INCOMING=/big/stage/\n")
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
            return sb.copy_one(cfg, t, lib, False)
        finally:
            sb.transfer_cmd, sb.os.rename = orig

    def test_copy_lands_in_the_library_and_staging_is_left_empty(self):
        lib = os.path.join(self.tmp, "storage", "shows")
        os.makedirs(lib)
        ok, path, msg = self._copy(sb.Config(self.env), lib)
        self.assertTrue(ok, msg)
        self.assertEqual(path, os.path.join(lib, "Show.S01"))
        self.assertTrue(os.path.isfile(os.path.join(lib, "Show.S01", "ep.mkv")))
        self.assertFalse(os.path.exists(os.path.join(lib, ".seedbox-incoming")))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "storage", "seedbox-incoming", "shows")))

    def test_sonarr_grab_stays_inside_the_library_drive(self):
        # tv-sonarr lands in a hidden folder of the library: staged next to it, renamed in, and
        # Sonarr's import from there to /shows/<Show> is a rename too (no second copy)
        lib = os.path.join(self.tmp, "storage", "shows")
        dest = os.path.join(lib, ".seedbox-tv-sonarr")
        os.makedirs(lib)
        ok, path, msg = self._copy(sb.Config(self.env), dest)
        self.assertTrue(ok, msg)
        self.assertEqual(path, os.path.join(dest, "Show.S01"))
        self.assertTrue(os.path.isfile(os.path.join(dest, "Show.S01", "ep.mkv")))
        self.assertEqual(os.listdir(dest), ["Show.S01"])            # staging folder removed
        self.assertEqual(sorted(os.listdir(lib)), [".seedbox-tv-sonarr"])   # nothing visible to Plex

    def test_staging_on_another_drive_is_copied_in(self):
        import errno as _errno
        real = os.rename

        def cross_drive(a, b):
            if os.sep + os.path.join("storage", "seedbox-incoming") + os.sep in a:   # the outside staging
                raise OSError(_errno.EXDEV, "Invalid cross-device link")
            if a.startswith(lib) and os.path.basename(b) == "Show.S01":
                seen.append(a)   # what was renamed into the library
            return real(a, b)
        seen = []
        lib = os.path.join(self.tmp, "storage", "shows")
        os.makedirs(lib)
        with open(self.env, "a") as fh:   # staging set to another drive
            fh.write(f"SEEDBOX_INCOMING={os.path.join(self.tmp, 'storage', 'seedbox-incoming')}\n")
        ok, path, msg = self._copy(sb.Config(self.env), lib, rename=cross_drive)
        self.assertTrue(ok, msg)
        self.assertTrue(os.path.isfile(os.path.join(lib, "Show.S01", "ep.mkv")))
        # copied into a hidden folder on the library's drive, then renamed in whole
        self.assertEqual(len(seen), 1)
        self.assertIn(os.sep + ".seedbox-incoming" + os.sep, seen[0])
        self.assertFalse(os.path.exists(os.path.join(lib, ".seedbox-incoming")))

    def test_copy_started_in_the_old_staging_is_finished_there(self):
        lib = os.path.join(self.tmp, "downloads", "audiobooks")
        old = os.path.join(lib, ".seedbox-incoming", "Show.S01")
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
        self.assertEqual(targets, [os.path.join(lib, ".seedbox-incoming")])
        self.assertTrue(os.path.isfile(os.path.join(lib, "Show.S01", "ep.mkv")))
        self.assertFalse(os.path.exists(os.path.join(lib, ".seedbox-incoming")))


class NoEarlyScan(unittest.TestCase):
    """A Sonarr/Radarr grab isn't in the library until it's imported: no whole-library scan then,
    the bot scans its folder after the import and says "Ready to watch" once Plex lists it."""

    def setUp(self):
        self._dir, sb.STATE_DIR = sb.STATE_DIR, tempfile.mkdtemp()
        env = os.path.join(self.tmp_dir(), "seedbox.env")
        with open(env, "w") as fh:
            fh.write("SEEDBOX_QBIT_URL=x\n")
        self.cfg = sb.Config(env)
        self.saved = {k: getattr(sb, k) for k in ("Qbit", "copy_one", "arr_import", "rescan_libraries",
                                                    "telegram", "dest_for", "cleanup_candidates")}
        self.sent, self.scans = [], []

        class Q:
            def __init__(s, cfg): pass
            def login(s): pass
            def torrents(s): return [{"hash": "h1", "name": "Show.S01E01.mkv", "progress": 1,
                                      "category": self.cat, "size": 5, "tags": ""}]
            def add_tag(s, h, t): pass

        sb.Qbit = Q
        sb.dest_for = lambda cfg, t: "/storage/shows/.seedbox-tv-sonarr"
        sb.copy_one = lambda cfg, t, d, dry: (True, d + "/Show.S01E01.mkv", "5 B, rclone")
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
    """Public torrents leave the seedbox once the Pi has them; private ones never do."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.env = os.path.join(self.tmp, "seedbox.env")
        with open(self.env, "w") as fh:
            fh.write("SEEDBOX_QBIT_URL=x\n")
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
        for line, want in (("SEEDBOX_PUBLIC_DELETE=dry", "dry"), ("SEEDBOX_PUBLIC_DELETE=off", "off"),
                           ("SEEDBOX_STOP_PUBLIC=off", "off")):
            with open(self.env, "w") as fh:
                fh.write(f"SEEDBOX_QBIT_URL=x\n{line}\n")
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

    def test_private_trackers_never_go(self):
        self.trackers = [{"url": "https://tracker.privtracker.example/a/k/announce"}]
        self.assertEqual(self.pick(), [])
        self.trackers = [{"url": "https://t.booktracker.example/tracker.php/k/announce"}]
        self.assertEqual(self.pick(), [])
        self.trackers = [{"url": "udp://open.example:1337/announce"}]
        for kw in ({"private": True}, {"category": "pt-movies"}, {"category": "bkt"},
                   {"magnet_uri": "magnet:?xt=urn:btih:a&tr=https%3A%2F%2Ftracker.privtracker.example"}):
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
        self.env = os.path.join(tempfile.mkdtemp(), "seedbox.env")
        self.saved = {k: getattr(sb, k) for k in ("Qbit", "telegram", "public_cleanup_candidates",
                                                    "cleanup_candidates", "recovered")}
        self.sent, self.deleted = [], []
        test = self

        class Q:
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
            fh.write(f"SEEDBOX_QBIT_URL=x\n{line}\n")
        return sb.Config(self.env)

    def test_live_deletes_and_tells_once(self):
        sb.run(self.cfg(), dry=False)
        self.assertEqual(self.deleted, ["h1"])
        self.assertEqual(len(self.sent), 1)
        self.assertIn("still on the Pi", self.sent[0])
        self.assertTrue(sb.load_state()["synced"]["h1"]["deleted_on_seedbox"])

    def test_dry_only_reports_once(self):
        cfg = self.cfg("SEEDBOX_PUBLIC_DELETE=dry")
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
    """A Telegram warning when the seedbox nears its quota: once, again after 24 h, ✅ when back under."""

    def setUp(self):
        self.env = os.path.join(tempfile.mkdtemp(), "seedbox.env")
        self.saved = {k: getattr(sb, k) for k in ("telegram", "seedbox_used_pct")}
        self.sent, self.pct = [], 95.0
        sb.telegram = lambda cfg, text: self.sent.append(text)
        sb.seedbox_used_pct = lambda cfg, st: self.pct
        self.st = {"synced": {"h1": {"path": "/x"}}, "usage": {"used": 1_900_000_000_000, "at": time.time()},
                   "quota_warn": None}
        self.torrents = [{"hash": "h1", "size": 40_000_000_000}, {"hash": "h2", "size": 5}]

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(sb, k, v)

    def cfg(self, line=""):
        with open(self.env, "w") as fh:
            fh.write(f"SEEDBOX_QBIT_URL=x\nSEEDBOX_SSH_HOST=h\nSEEDBOX_QUOTA_GB=2000\n{line}\n")
        return sb.Config(self.env)

    def test_on_by_default_at_90(self):
        self.assertEqual(self.cfg().quota_warn_pct, 90.0)
        self.assertEqual(self.cfg("SEEDBOX_QUOTA_WARN_PCT=off").quota_warn_pct, 0.0)
        self.assertEqual(self.cfg("SEEDBOX_QUOTA_WARN_PCT=85").quota_warn_pct, 85.0)
        self.assertEqual(self.cfg("SEEDBOX_QUOTA_WARN_PCT=lots").quota_warn_pct, 90.0)

    def test_warns_once_with_what_is_on_the_pi(self):
        cfg = self.cfg()
        sb.quota_check(cfg, self.st, self.torrents, dry=False)
        sb.quota_check(cfg, self.st, self.torrents, dry=False)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("95% full (1900 of 2000 GB)", self.sent[0])
        self.assertIn("1 torrent(s) there are already on the Pi (40 GB)", self.sent[0])
        self.assertIn("SEEDBOX_DELETE_DRY_RUN=false", self.sent[0])     # PT clean-up still dry by default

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
        sb.quota_check(self.cfg("SEEDBOX_QUOTA_WARN_PCT=off"), self.st, self.torrents, dry=False)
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
            def __init__(s, cfg): pass
            def login(s): pass
            def torrents(s): return []
        sb.Qbit = Q

        def boom(cfg, st):
            raise OSError("ssh missing")
        sb.seedbox_used_pct = boom
        self.assertEqual(sb.run(self.cfg(), dry=False), 0)


if __name__ == "__main__":
    unittest.main()
