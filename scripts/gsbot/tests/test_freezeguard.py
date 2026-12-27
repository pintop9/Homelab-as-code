"""The bot restarts itself when its event loop is frozen, and only then (freezeguard.py)."""
import asyncio
import inspect
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from telegram.error import TimedOut
from telegram.ext import ApplicationHandlerStop

import freezeguard as fg

BOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class RealProcess(unittest.TestCase):
    """A real process with its own event loop and tiny intervals."""

    def run_bot(self, body, mode="on"):
        self.dir = self.enterContext(tempfile.TemporaryDirectory())
        self.flag = os.path.join(self.dir, "freeze_state.json")
        code = textwrap.dedent("""
            import asyncio, sys, time
            sys.path.insert(0, sys.argv[1])
            import freezeguard
            guard = freezeguard.Guard(limit=0.6, mode=sys.argv[2], every=0.1, recheck=0.2, flag=sys.argv[3])
            guard.start()
            def stuck_here(sec):
                time.sleep(sec)
        """) + textwrap.dedent(body) + "\nprint('still alive', flush=True)\n"
        return subprocess.run([sys.executable, "-c", code, BOT, mode, self.flag], cwd=self.dir,
                              capture_output=True, text=True, timeout=60)

    BLOCKED = """
        async def main():
            asyncio.create_task(guard.beating())
            await asyncio.sleep(0.3)
            stuck_here(%s)
        asyncio.run(main())
    """

    def test_a_blocked_loop_exits_1_with_every_stack_and_leaves_a_flag(self):
        r = self.run_bot(self.BLOCKED % 30)
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertNotIn("still alive", r.stdout)
        self.assertIn("stuck_here", r.stderr)               # the stack says where it hung
        self.assertIn("most recent call first", r.stderr)
        with open(self.flag) as f:
            self.assertGreaterEqual(json.load(f)["minutes"], 1)

    def test_report_mode_dumps_once_per_freeze_and_stays_alive(self):
        r = self.run_bot(self.BLOCKED % 4, mode="report")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "still alive"))
        self.assertEqual(r.stderr.count("event loop has been frozen"), 1)
        self.assertIn("stuck_here", r.stderr)
        self.assertFalse(os.path.exists(self.flag))

    def test_a_healthy_loop_with_a_busy_thread_stays_alive(self):
        r = self.run_bot("""
            async def main():
                asyncio.create_task(guard.beating())
                await asyncio.to_thread(time.sleep, 3)      # a long file copy isn't a freeze
            asyncio.run(main())
        """)
        self.assertEqual((r.returncode, r.stdout.strip(), r.stderr), (0, "still alive", ""))

    def test_before_the_first_beat_nothing_happens(self):
        r = self.run_bot("stuck_here(3)")
        self.assertEqual((r.returncode, r.stdout.strip(), r.stderr), (0, "still alive", ""))

    def test_a_stopped_guard_leaves_a_slow_shutdown_alone(self):
        r = self.run_bot("""
            async def main():
                asyncio.create_task(guard.beating())
                await asyncio.sleep(0.3)
            asyncio.run(main())
            guard.stop()
            stuck_here(3)
        """)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "still alive"))


class SlowForAMoment(unittest.TestCase):
    def watch(self, clock, on_recheck):
        """One pass of the thread's check with a fake clock; on_recheck runs during the second wait."""
        g = fg.Guard(limit=600, mode="on", flag="/nonexistent/x")
        g.beat, waits = 0.0, []

        def wait(sec):
            waits.append(sec)
            if len(waits) == 2:
                on_recheck(g, clock)
            return len(waits) > 2
        g._stop = SimpleNamespace(wait=wait, is_set=lambda: False)
        with patch.object(fg.time, "monotonic", side_effect=lambda: clock[0]), patch.object(g, "_act") as act:
            g._watch()
        return act

    def test_a_beat_during_the_second_look_means_it_was_only_slow(self):
        def beats(g, clock):
            clock[0] += 30
            g.beat = clock[0]
        self.watch([5000.0], beats).assert_not_called()

    def test_a_second_look_that_was_itself_stretched_does_not_count(self):
        def stalled(_g, clock):
            clock[0] += 300
        self.watch([5000.0], stalled).assert_not_called()

    def test_still_no_beat_after_the_second_look_acts(self):
        def nothing(_g, clock):
            clock[0] += 30
        self.watch([5000.0], nothing).assert_called_once()


class Settings(unittest.TestCase):
    def test_empty_and_odd_values(self):
        for raw, want in (("", "on"), ("on", "on"), ("report", "report"), ("OFF", "off"), ("0", "off"), ("typo", "on")):
            with patch.dict(os.environ, {"GSBOT_FREEZE_GUARD": raw}):
                self.assertEqual(fg.mode(), want, raw)
        for raw, want in (("", 600), ("20", 1200), ("1", 180), ("-5", 180), ("x", 600), ("nan", 600), ("inf", 600)):
            with patch.dict(os.environ, {"GSBOT_FREEZE_MINUTES": raw}):
                self.assertEqual(fg.limit_seconds(), want, raw)


class Register(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.flag = os.path.join(self.enterContext(tempfile.TemporaryDirectory()), "freeze_state.json")
        self.enterContext(patch.object(fg, "FLAG_FILE", self.flag))
        self.enterContext(patch.object(fg.Guard, "start"))
        self.enterContext(patch.dict(os.environ, {"GSBOT_FREEZE_GUARD": "", "TELEGRAM_ALLOWED_USER_ID": "42"}))
        self.addCleanup(fg.stop)
        self.app = SimpleNamespace(add_handler=Mock(), job_queue=Mock(), post_init=None, post_shutdown=None)

    def flagged(self):
        with open(self.flag, "w") as f:
            json.dump({"minutes": 12, "update_id": 500}, f)

    async def test_the_owner_is_told_once_and_the_flag_stays_until_it_was_sent(self):
        self.flagged()
        fg.register(self.app)
        job = self.app.job_queue.run_once.call_args.args[0]
        bot = SimpleNamespace(send_message=AsyncMock(side_effect=TimedOut()))
        await job(SimpleNamespace(bot=bot))
        self.assertTrue(os.path.exists(self.flag))
        self.assertEqual(self.app.job_queue.run_once.call_count, 2)       # tried again later
        bot.send_message = AsyncMock()
        await self.app.job_queue.run_once.call_args.args[0](SimpleNamespace(bot=bot))
        self.assertEqual(bot.send_message.await_args.args[0], 42)
        self.assertIn("frozen for 12 min and restarted itself", bot.send_message.await_args.args[1])
        self.assertFalse(os.path.exists(self.flag))
        self.assertEqual(self.app.job_queue.run_once.call_count, 2)

    async def test_the_command_it_froze_on_does_not_run_again(self):
        """os._exit can come before Telegram heard that the update was taken: it is sent again."""
        self.flagged()
        fg.register(self.app)
        note = self.app.add_handler.call_args.args[0].callback
        self.assertLess(self.app.add_handler.call_args.kwargs["group"], -100)
        for uid in (499, 500):
            with self.assertRaises(ApplicationHandlerStop):
                await note(SimpleNamespace(update_id=uid), None)
        await note(SimpleNamespace(update_id=501), None)                  # a new one goes through
        self.assertEqual(fg._guard.update_id, 501)

    async def test_no_flag_no_message_and_the_beat_runs_on_the_bots_loop(self):
        fg.register(self.app)
        self.app.job_queue.run_once.assert_not_called()
        self.assertIsNone(fg._guard.beat)
        await self.app.post_init(self.app)
        await asyncio.sleep(0)
        self.assertIsNotNone(fg._guard.beat)
        await self.app.post_shutdown(self.app)
        self.assertTrue(fg._guard._stop.is_set())

    def test_off_starts_nothing(self):
        with patch.dict(os.environ, {"GSBOT_FREEZE_GUARD": "off"}):
            fg.register(self.app)
        fg.Guard.start.assert_not_called()
        self.assertIsNone(self.app.post_init)

    def test_only_main_starts_it_and_stops_it_after_polling(self):
        import gsbot2
        self.assertNotIn("freezeguard", inspect.getsource(gsbot2.build_app))   # tgsim and the tests use this
        order = []
        app = SimpleNamespace(run_polling=lambda **_k: order.append("poll"))
        with patch.object(gsbot2, "_parse_cli_args", return_value=SimpleNamespace(debug=None)), \
                patch.object(gsbot2, "TOKEN", "x"), patch.object(gsbot2, "build_app", return_value=app), \
                patch.object(gsbot2.fixer, "maybe_reexec", side_effect=lambda: order.append("reexec")), \
                patch.object(fg, "register", side_effect=lambda a: order.append("guard")), \
                patch.object(fg, "stop", side_effect=lambda: order.append("stop")):
            gsbot2.main()
        self.assertEqual(order, ["guard", "poll", "stop", "reexec"])


if __name__ == "__main__":
    unittest.main()
