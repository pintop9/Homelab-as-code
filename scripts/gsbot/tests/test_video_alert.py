"""📺 Ready to watch waits for the offsite box sync's copy to finish and reports its final path and size."""
import os
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch


class VideoAlert(unittest.IsolatedAsyncioTestCase):
    def test_copies_in_progress_are_skipped(self):
        import gsbot2
        old = time.time() - 3600
        raw = "\n".join(f"{old}|{p}" for p in (
            "/storage/shows/.offsite-incoming/Fauda.S05/Fauda.S05E01.mkv",
            "/storage/shows/Show/.rsync-partial/Show.S01E01.mkv",
            "/storage/shows/Fauda.S05/Fauda.S05E01.mkv",
            "/storage/shows/.tv-sonarr/Show/Season 1/Show.S01E02.mkv"))
        with patch.object(gsbot2, "VIDEO_PATHS", ["/storage/shows"]), \
                patch.object(gsbot2.media_host, "isdir", return_value=True), \
                patch.object(gsbot2, "run_command", return_value=raw):
            files = gsbot2.scan_videos()
        self.assertEqual(sorted(files), ["/storage/shows/.tv-sonarr/Show/Season 1/Show.S01E02.mkv",
                                         "/storage/shows/Fauda.S05/Fauda.S05E01.mkv"])

    def test_the_five_minute_find_runs_at_low_priority_on_the_media_pc(self):
        import gsbot2
        cmds = []
        with patch.object(gsbot2, "VIDEO_PATHS", ["/storage/shows"]), \
                patch.object(gsbot2.media_host, "isdir", return_value=True), \
                patch.object(gsbot2.media_host, "HOST", "media@pc"), \
                patch.object(gsbot2, "run_command", side_effect=lambda c, timeout=None: cmds.append(c) or ""):
            gsbot2.scan_videos()
        cmd = cmds[0]
        self.assertTrue(cmd.startswith("ssh "))
        remote = cmd.split(" -- ", 1)[1]           # what runs on the media PC
        self.assertIn("nice -n 19", remote)
        self.assertIn("ionice -c3", remote)
        self.assertLess(remote.index("nice -n 19"), remote.index("find "))

    async def test_moved_files_are_not_announced_with_zero_size(self):
        import gsbot2
        d = tempfile.mkdtemp()
        gone = os.path.join(d, ".offsite-incoming", "Fauda.S05", "Fauda.S05E01.mkv")
        pending = {os.path.join(d, ".offsite-incoming"): {"title": "Fauda", "files": [gone], "last": 0}}
        saved = {}
        with patch.object(gsbot2, "scan_videos", return_value={}), \
                patch.object(gsbot2, "load_json", side_effect=lambda f, dflt: {} if f == gsbot2.VIDEO_SNAPSHOT_FILE else pending), \
                patch.object(gsbot2, "save_json", side_effect=lambda f, v: saved.__setitem__(f, v)), \
                patch.object(gsbot2, "_active_download_names", return_value=[]), \
                patch.object(gsbot2, "broadcast", new_callable=AsyncMock) as bc:
            await gsbot2.check_videos(SimpleNamespace(), {})
        bc.assert_not_called()
        self.assertEqual(saved[gsbot2.VIDEO_PENDING_FILE], {})


if __name__ == "__main__":
    unittest.main()
