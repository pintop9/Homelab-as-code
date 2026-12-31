import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import offsite_view as sv  # noqa: E402


class ParseTransfer(unittest.TestCase):
    def test_rclone_copyto(self):
        t = sv.parse_transfer(["rclone", "copyto", ":sftp,host=x:/home/u/done/Show.S01", "/storage/shows/.offsite-incoming/Show.S01",
                               "--transfers=4"])
        self.assertEqual(t["name"], "Show.S01")
        self.assertEqual(t["local"], "/storage/shows/.offsite-incoming/Show.S01")

    def test_sftp_tuning_flags_dont_change_what_it_reads(self):
        t = sv.parse_transfer(["rclone", "copyto", ":sftp,host=x:/home/u/done/Movie", "/storage/movies/.offsite-incoming/Movie",
                               "--sftp-chunk-size=255k",
                               "--sftp-ciphers=chacha20-poly1305@openssh.com aes128-gcm@openssh.com aes128-ctr"])
        self.assertEqual((t["name"], t["local"]), ("Movie", "/storage/movies/.offsite-incoming/Movie"))

    def test_colon_in_the_offsite_path(self):
        remote = (":sftp,host=h,user=u,port=22,key_file='/home/a/.ssh/k',ask_password=false,"
                  "known_hosts_file='/home/a/.ssh/known_hosts':/home/u/done/Title: Subtitle (2024)")
        t = sv.parse_transfer(["rclone", "copyto", remote, "/storage/movies/.offsite-incoming/Title: Subtitle (2024)"])
        self.assertEqual(t["name"], "Title: Subtitle (2024)")
        self.assertEqual(sv._remote_path("named:/a:b"), "/a:b")
        self.assertEqual(sv._remote_path("/plain"), "/plain")

    def test_not_a_copy(self):
        self.assertIsNone(sv.parse_transfer(["rclone", "lsjson", ":sftp:/x"]))
        self.assertIsNone(sv.parse_transfer(["python3", "x.py"]))


class OnlyChanges(unittest.TestCase):
    """The offsite box's list: one login, then /sync/maindata with the last rid (only what changed)."""

    class Q:
        def __init__(self, answers):
            self.answers, self.rids, self.logins = list(answers), [], 0

        def login(self):
            self.logins += 1

        def maindata(self, rid):
            self.rids.append(rid)
            return self.answers.pop(0)

    def setUp(self):
        self.addCleanup(sv._session.update, rid=0, rows={}, qb=None, key=None)
        sv._session.update(rid=0, rows={})

    def test_merges_changes_and_logs_in_once(self):
        qb = self.Q([{"rid": 1, "full_update": True, "torrents": {
                         "a": {"name": "A", "progress": 0.5, "size": 10}, "b": {"name": "B", "progress": 1}}},
                     {"rid": 2, "torrents": {"a": {"progress": 1}}, "torrents_removed": ["b"]},
                     {"rid": 3}])
        sv._torrents(qb)
        rows = sv._torrents(qb)
        self.assertEqual(rows, [{"name": "A", "progress": 1, "size": 10, "hash": "a"}])
        rows[0]["_name"] = "changed"                       # callers' marks don't leak into the kept rows
        self.assertNotIn("_name", sv._torrents(qb)[0])
        self.assertEqual(qb.rids, [0, 1, 2])
        self.assertEqual(qb.logins, 1)

    def test_full_update_starts_over(self):
        qb = self.Q([{"rid": 1, "full_update": True, "torrents": {"a": {"name": "A"}}},
                     {"rid": 9, "full_update": True, "torrents": {"c": {"name": "C"}}}])
        sv._torrents(qb)
        self.assertEqual([t["hash"] for t in sv._torrents(qb)], ["c"])


class Written(unittest.TestCase):
    def test_presized_file_counts_real_blocks(self):
        with tempfile.NamedTemporaryFile() as f:
            f.truncate(50 * 2**20)  # sparse, like rclone's pre-sized file
            done, size = sv.written(f.name)
            self.assertEqual(size, 50 * 2**20)
            self.assertLess(done, size)


class Waiting(unittest.TestCase):
    def test_seed_only_is_not_waiting_to_copy(self):
        from unittest import mock
        info = {"torrents": [
            {"_name": "Prestige", "progress": 1, "size": 5, "_synced": False, "_no_copy": True},
            {"_name": "Show", "progress": 1, "size": 7, "_synced": False, "_no_copy": False},
            {"_name": "Done", "progress": 1, "size": 9, "_synced": True, "_no_copy": False}], "files": {}}
        with mock.patch.object(sv, "running_transfers", return_value=[]), \
             mock.patch.object(sv, "offsite_info", return_value=info):
            snap = sv.snapshot()
        self.assertEqual([w["name"] for w in snap["waiting"]], ["Show"])


class LeftOutFiles(unittest.TestCase):
    """A movie or show gets only its video and subtitles: a sample or .nfo isn't a file still to come,
    and a torrent the sync refused isn't waiting to copy."""

    def info(self, state):
        import importlib.util
        from unittest import mock
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                            "offsite", "offsite_sync.py")
        spec = importlib.util.spec_from_file_location("offsite_sync_for_view", path)
        sync = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sync)
        env = os.path.join(tempfile.mkdtemp(), "offsite.env")
        with open(env, "w") as fh:
            fh.write("OFFSITE_QBIT_URL=x\nOFFSITE_SSH_HOST=h\nOFFSITE_SSH_USER=u\n"
                     "OFFSITE_DEST=sb-shows:/storage/shows\n")
        cfg = sync.Config(env)
        files = [{"name": "Rel/Rel.mkv", "size": 900}, {"name": "Rel/Rel.nfo", "size": 2},
                 {"name": "Rel/Sample/rel-sample.mkv", "size": 30}]

        class Q:
            def _req(s, path):
                import json
                return json.dumps(files)
        rows = [{"hash": "h", "name": "Rel", "category": "sb-shows", "content_path": "/d/Rel", "progress": 1,
                 "size": 932, "tags": ""}]
        sv._offsite_cache.update(t=0, torrents=[], files={}, error="")
        with mock.patch.object(sv, "_client", return_value=(sync, cfg, Q())), \
             mock.patch.object(sv, "_torrents", return_value=rows), \
             mock.patch.object(sync, "load_state", return_value=state):
            return sv._offsite_info(["Rel"])

    def test_only_the_copied_files_are_expected(self):
        info = self.info({"synced": {}})
        self.assertEqual(info["files"]["Rel"], {"Rel.mkv": 900})
        self.assertFalse(info["torrents"][0]["_no_copy"])

    def test_a_refused_torrent_is_not_waiting(self):
        info = self.info({"synced": {}, "refused": {"h": {"why": "x", "category": "sb-shows"}}})
        self.assertTrue(info["torrents"][0]["_no_copy"])
        info = self.info({"synced": {}, "refused": {"h": {"why": "x", "category": "sb-other"}}})
        self.assertFalse(info["torrents"][0]["_no_copy"])     # moved to another category: looked at again


class Render(unittest.TestCase):
    def test_files_and_buttons(self):
        g = 2**30
        snap = {"at": time.time(), "error": "", "transfers": [{
            "name": "Show.S01", "done": 3 * g, "total": 4 * g, "rate": 10 * 2**20, "files": [
                {"name": "E01.mkv", "done": 2 * g, "total": 2 * g, "rate": None},
                {"name": "E02.mkv", "done": 1 * g, "total": 2 * g, "rate": 10 * 2**20}]}],
            "waiting": [{"name": "Other.S02", "size": 5 * g}],
            "downloading": [{"name": "New.S01", "progress": 0.5, "eta": 600}]}
        text, kb = sv.render(snap)
        self.assertIn("✅ E01.mkv", text)
        self.assertIn("⬇️ E02.mkv", text)
        self.assertIn("Waiting to copy", text)
        self.assertIn("50%", text)
        datas = [b.callback_data for row in kb.inline_keyboard for b in row]
        self.assertTrue(all(d.startswith("ul:") for d in datas))
        self.assertLess(len(text), 4096)

    def test_one_episode_with_extras_reads_as_one_episode(self):
        """Issue #262: every file of 'Ted.Lasso.S04E10.2160p.WEB.H265-CAKES' read 'S04E10 · 2160p'."""
        g, m = 2**30, 2**20
        rel = "Ted.Lasso.S04E10.2160p.WEB.H265-CAKES"
        snap = {"at": time.time(), "error": "", "waiting": [], "downloading": [], "transfers": [{
            "name": rel, "done": 6 * g, "total": 8 * g, "rate": 10 * m, "files": [
                {"name": rel + ".mkv", "done": 6 * g, "total": 8 * g, "rate": 4 * m},
                {"name": "Sample/" + rel.lower() + "-sample.mkv", "done": 178 * m, "total": 184 * m, "rate": 7 * m},
                {"name": rel + ".nfo", "done": 2000, "total": 2000, "rate": None},
                {"name": rel + ".sfv", "done": 90, "total": 90, "rate": None}]}]}
        text, _ = sv.render(snap)
        self.assertNotIn("2160p</", text)
        self.assertNotIn("· 2160p", text)
        self.assertIn("⬇️ S04E10\n", text)
        self.assertIn("-sample.mkv", text)
        self.assertIn(rel + ".nfo", text)
        self.assertEqual(text.count("⬇️ S04E10"), 1)

    def test_short_labels(self):
        self.assertEqual(sv._short("Show.S01E03.The.Title.2160p.NF.WEB-DL.mkv"), "S01E03 · The Title")
        self.assertEqual(sv._short("Show.S02E05.mkv"), "S02E05")
        self.assertEqual(sv._short("Show.S02E05.1080p.WEBRip.x265.mkv"), "S02E05")
        self.assertEqual(sv._short("Subs/Show.S02E05.English.srt"), "Show.S02E05.English.srt")

    def test_two_files_with_one_label_show_real_names(self):
        snap = {"at": time.time(), "error": "", "waiting": [], "downloading": [], "transfers": [{
            "name": "X", "done": 2, "total": 4, "rate": None, "files": [
                {"name": "A.S01E01.mkv", "done": 1, "total": 2, "rate": None},
                {"name": "B/A.S01E01.1080p.mkv", "done": 1, "total": 2, "rate": None}]}]}
        text, _ = sv.render(snap)
        self.assertIn("A.S01E01.mkv", text)
        self.assertIn("A.S01E01.1080p.mkv", text)

    def test_total_on_top_then_each_file_by_name(self):
        g, m = 2**30, 2**20
        movie = "The.Odyssey.2026.UHD.BluRay.2160p.DV.HEVC.mkv"
        snap = {"at": time.time(), "error": "", "waiting": [], "downloading": [], "transfers": [
            {"name": movie, "done": 60 * g, "total": 80 * g, "rate": 6 * m, "files": [
                {"name": movie, "done": 60 * g, "total": 80 * g, "rate": 6 * m}]},
            {"name": "Show.S01", "done": 10 * g, "total": 20 * g, "rate": 4 * m, "files": [
                {"name": "Show.S01E01.mkv", "done": 10 * g, "total": 10 * g, "rate": None},
                {"name": "Show.S01E02.mkv", "done": 0, "total": 10 * g, "rate": 4 * m}]}]}
        text, _ = sv.render(snap)
        self.assertIn("📦 <b>Total</b> · 3 files", text)
        self.assertIn("<b>70%</b> · 70.0 GB of 100.0 GB · ⚡ 10 MB/s", text)
        self.assertLess(text.index("Total"), text.index("The.Odyssey"))
        self.assertEqual(text.count("The.Odyssey"), 1)          # the one-file copy is not shown twice
        self.assertIn("⬇️ " + movie, text)
        self.assertIn("📁 <b>Show.S01</b> · 50% · 10.0 GB of 20.0 GB", text)
        self.assertIn("✅ S01E01", text)

    def test_one_copy_still_has_the_total_line(self):
        snap = {"at": time.time(), "error": "", "waiting": [], "downloading": [], "transfers": [
            {"name": "A.mkv", "done": 1, "total": 4, "rate": None, "files": [
                {"name": "A.mkv", "done": 1, "total": 4, "rate": None}]}]}
        text, _ = sv.render(snap)
        self.assertIn("📦 <b>Total</b> · 1 file\n", text)
        self.assertIn("speed shows from the next", text)

    def test_nothing_running(self):
        text, _ = sv.render({"at": time.time(), "error": "", "transfers": [], "waiting": [], "downloading": []})
        self.assertIn("Offsite box", text)



class OneLookAtATime(unittest.TestCase):
    def test_two_live_views_never_look_at_once(self):
        import threading
        active, most = [0], [0]

        def slow(names):
            active[0] += 1
            most[0] = max(most[0], active[0])
            time.sleep(0.05)
            active[0] -= 1
            return {}
        orig = sv._offsite_info
        sv._offsite_info = slow
        try:
            ts = [threading.Thread(target=sv.offsite_info, args=([],)) for _ in range(4)]
            [t.start() for t in ts]
            [t.join() for t in ts]
        finally:
            sv._offsite_info = orig
        self.assertEqual(most[0], 1)

if __name__ == "__main__":
    unittest.main()
