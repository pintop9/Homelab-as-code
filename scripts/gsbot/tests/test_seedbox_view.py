import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import seedbox_view as sv  # noqa: E402


class ParseTransfer(unittest.TestCase):
    def test_rclone_copyto(self):
        t = sv.parse_transfer(["rclone", "copyto", ":sftp,host=x:/home/u/done/Show.S01", "/storage/shows/.seedbox-incoming/Show.S01",
                               "--transfers=4"])
        self.assertEqual(t["name"], "Show.S01")
        self.assertEqual(t["local"], "/storage/shows/.seedbox-incoming/Show.S01")

    def test_not_a_copy(self):
        self.assertIsNone(sv.parse_transfer(["rclone", "lsjson", ":sftp:/x"]))
        self.assertIsNone(sv.parse_transfer(["python3", "x.py"]))


class Written(unittest.TestCase):
    def test_presized_file_counts_real_blocks(self):
        with tempfile.NamedTemporaryFile() as f:
            f.truncate(50 * 2**20)  # sparse, like rclone's pre-sized file
            done, size = sv.written(f.name)
            self.assertEqual(size, 50 * 2**20)
            self.assertLess(done, size)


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

    def test_nothing_running(self):
        text, _ = sv.render({"at": time.time(), "error": "", "transfers": [], "waiting": [], "downloading": []})
        self.assertIn("Seedbox", text)


if __name__ == "__main__":
    unittest.main()
