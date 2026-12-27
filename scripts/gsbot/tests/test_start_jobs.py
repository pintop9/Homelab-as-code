"""Jobs that run once at the bot's start are tried again when they fail (freezeguard.run_at_start)."""
import asyncio
import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from telegram.error import BadRequest, TimedOut

import ai_mode
import arr_watchlist
import fixer
import hermes
import hermes_jobs
import keys_alert
import menu


class Queue:
    """job_queue.run_once that keeps what was scheduled: [(callback, seconds, name)]."""

    def __init__(self):
        self.jobs = []

    def run_once(self, callback, when, name=None):
        self.jobs.append((callback, when, name))

    def run_daily(self, *a, **k):
        pass

    run_repeating = run_daily


def app_with(queue):
    return SimpleNamespace(job_queue=queue, add_handler=lambda *a, **k: None)


class Helper(unittest.IsolatedAsyncioTestCase):
    async def drain(self, job):
        import freezeguard
        q, waits = Queue(), []
        freezeguard.run_at_start(q, job, when=3, name="x")
        while q.jobs:
            cb, when, _name = q.jobs.pop(0)
            waits.append(when)
            await cb(None)
        return waits

    async def test_a_failing_job_is_tried_after_1_5_and_15_minutes_then_left(self):
        self.assertEqual(await self.drain(AsyncMock(return_value=False)), [3, 60, 300, 900])
        self.assertEqual(await self.drain(AsyncMock(side_effect=OSError("down"))), [3, 60, 300, 900])

    async def test_a_job_that_worked_never_runs_again(self):
        self.assertEqual(await self.drain(AsyncMock(return_value=None)), [3])
        self.assertEqual(await self.drain(AsyncMock(side_effect=[False, True])), [3, 60])


class StartJob(unittest.IsolatedAsyncioTestCase):
    """Base: no tests of its own."""

    async def assert_retried(self, queue, name, ctx):
        """The start-up job `name` failed once: the same job is scheduled again."""
        cb = next(j for j in queue.jobs if j[2] == name)[0]
        n = len(queue.jobs)
        await cb(ctx)
        self.assertEqual(len(queue.jobs), n + 1, f"{name} failed and was never tried again")
        self.assertEqual(queue.jobs[-1][2], name)
        return queue.jobs[-1][0]


class SmallJobs(StartJob):
    async def test_the_command_list(self):
        q = Queue()
        menu.register(app_with(q))
        bot = SimpleNamespace(set_my_commands=AsyncMock(side_effect=[TimedOut(), None]))
        ctx = SimpleNamespace(bot=bot)
        again = await self.assert_retried(q, q.jobs[0][2], ctx)
        n = len(q.jobs)
        await again(ctx)
        self.assertEqual((bot.set_my_commands.await_count, len(q.jobs)), (2, n))

    async def test_the_key_check_when_the_message_or_the_check_fails(self):
        for check, bot_err in ((Mock(return_value=("text", {})), TimedOut()), (Mock(side_effect=OSError), None)):
            q = Queue()
            with patch.object(keys_alert, "OWNER_ID", 1), patch.object(keys_alert, "enabled", return_value=True), \
                    patch.object(keys_alert, "run_check", check), patch.object(keys_alert, "mark_sent") as sent:
                keys_alert.register(app_with(q))
                await self.assert_retried(q, "keys_alert_start", SimpleNamespace(
                    bot=SimpleNamespace(send_message=AsyncMock(side_effect=bot_err))))
            sent.assert_not_called()

    async def test_bot_is_back_keeps_its_flag_until_the_message_went_out(self):
        with tempfile.TemporaryDirectory() as d, patch.object(fixer, "BOT_DIR", d), \
                patch.object(fixer, "OWNER_ID", 42), patch.object(fixer, "build_info", return_value="b"):
            flag = os.path.join(d, ".fix_restarted")
            open(flag, "w").close()
            q = Queue()
            fixer.register(app_with(q))
            bot = SimpleNamespace(send_message=AsyncMock(side_effect=[TimedOut(), None]))
            ctx = SimpleNamespace(bot=bot)
            again = await self.assert_retried(q, q.jobs[0][2], ctx)
            self.assertTrue(os.path.exists(flag))
            await again(ctx)
            self.assertFalse(os.path.exists(flag))
            await again(ctx)
            self.assertEqual(bot.send_message.await_count, 2)


class PlexWatchlistSetup(StartJob):
    def setUp(self):
        d = self.enterContext(tempfile.TemporaryDirectory())
        self.state = {}
        self.enterContext(patch.multiple(
            arr_watchlist, OWNER_ID=42, PLEX_TOKEN="t", MINUTES=0,
            prefer_public_apps=lambda: [], load_state=lambda: dict(self.state), save_state=self.save))
        self.bot = SimpleNamespace(send_message=AsyncMock())
        self.d = d

    def save(self, st):
        self.state = dict(st)

    async def test_a_failed_setup_is_not_recorded_is_told_once_and_runs_again(self):
        down = "🎬 Radarr: ❌ timed out\n📺 Sonarr: already set up ✅".replace(
            "🎬 Radarr", arr_watchlist.APPS["radarr"]["label"]).replace("📺 Sonarr", arr_watchlist.APPS["sonarr"]["label"])
        fine = down.replace("❌ timed out", "already set up ✅")
        q = Queue()
        with patch.object(arr_watchlist, "setup_all", side_effect=[down, down, fine]):
            arr_watchlist.register(app_with(q))
            ctx = SimpleNamespace(bot=self.bot)
            again = await self.assert_retried(q, "arr_watchlist_setup", ctx)
            self.assertNotIn("last_setup", self.state)
            await again(ctx)
            self.assertEqual(self.bot.send_message.await_count, 1)
            n = len(q.jobs)
            await q.jobs[-1][0](ctx)
        self.assertEqual(self.state["last_setup"], fine)
        self.assertEqual(len(q.jobs), n)

    async def test_what_was_added_is_still_told_when_the_first_message_failed(self):
        q = Queue()
        self.bot.send_message.side_effect = [TimedOut(), None]
        with patch.object(arr_watchlist, "setup_all", side_effect=["Radarr: added list", "Radarr: already set up ✅"]):
            arr_watchlist.register(app_with(q))
            ctx = SimpleNamespace(bot=self.bot)
            again = await self.assert_retried(q, "arr_watchlist_setup", ctx)
            await again(ctx)
        self.assertIn("added list", self.bot.send_message.await_args.args[1])
        self.assertEqual(self.state["last_setup"], "Radarr: already set up ✅")

    async def test_a_setting_only_you_can_change_is_not_a_failure(self):
        text = f"{arr_watchlist.APPS['radarr']['label']}: set up\n   ❌ the torrent download client is turned off"
        q = Queue()
        with patch.object(arr_watchlist, "setup_all", return_value=text):
            arr_watchlist.register(app_with(q))
            await q.jobs[0][0](SimpleNamespace(bot=self.bot))
        self.assertEqual((len(q.jobs), self.state["last_setup"]), (1, text))


class PinnedBars(StartJob):
    def setUp(self):
        d = self.enterContext(tempfile.TemporaryDirectory())
        self.file = os.path.join(d, "ai_mode_state.json")
        with open(self.file, "w") as f:
            json.dump({"7": {"mode": "ai", "bar": 55}}, f)
        self.enterContext(patch.multiple(ai_mode, STATE_FILE=self.file, _modes={}, _stale={}))
        self.bot = SimpleNamespace(unpin_chat_message=AsyncMock(), edit_message_text=AsyncMock(),
                                   delete_message=AsyncMock())

    def saved(self):
        with open(self.file) as f:
            return json.load(f)

    async def test_an_old_bar_is_remembered_until_it_was_really_cleaned(self):
        q, ctx = Queue(), SimpleNamespace(bot=self.bot)
        self.bot.unpin_chat_message.side_effect = [TimedOut(), None]
        ai_mode.register(app_with(q))
        again = await self.assert_retried(q, "ai_mode_stale_pins", ctx)
        ai_mode._save()
        self.assertEqual(self.saved(), {"7": {"mode": "ai", "bar": 55}})
        n = len(q.jobs)
        await again(ctx)
        self.assertEqual((ai_mode._stale, self.saved(), len(q.jobs)), ({}, {}, n))

    async def test_a_deleted_message_counts_as_cleaned(self):
        q = Queue()
        self.bot.unpin_chat_message.side_effect = BadRequest("Message to unpin not found")
        self.bot.edit_message_text.side_effect = BadRequest("Message to edit not found")
        ai_mode.register(app_with(q))
        await q.jobs[0][0](SimpleNamespace(bot=self.bot))
        self.assertEqual((ai_mode._stale, self.saved(), len(q.jobs)), ({}, {}, 1))


class HermesResume(StartJob):
    def setUp(self):
        d = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(hermes_jobs, "DIR", d))
        self.enterContext(patch.multiple(hermes, URL="http://h", OWNER_ID=42))
        self.started = []
        self.enterContext(patch.object(hermes, "_queued", new=Mock(side_effect=self.queued)))
        self.app = SimpleNamespace(chat_data={42: {}}, create_task=lambda c: c.close(),
                                   bot=SimpleNamespace(send_message=AsyncMock()))
        self.addCleanup(lambda: getattr(hermes, "_taken", set()).clear())
        self.addCleanup(lambda: getattr(hermes, "_resume_notes", []).clear())

    def queued(self, *_a, job=None, **_k):
        self.started.append(job)
        return asyncio.sleep(0)

    async def test_running_it_twice_resumes_each_job_once_and_repeats_the_unsent_note(self):
        hermes_jobs.create(42, "b", {"parts": [{"text": "b"}]}, "kagent/hermes")
        lost = hermes_jobs.create(42, "c", {"parts": [{"text": "c"}]}, "kagent/hermes", source="alert")
        self.app.bot.send_message.side_effect = [TimedOut(), None]
        ctx = SimpleNamespace(application=self.app)
        self.assertIs(await hermes._resume_job(ctx), False)              # the note didn't go out
        self.assertIsNot(await hermes._resume_job(ctx), False)
        self.assertEqual(len(self.started), 1)
        self.assertIn(f"#{lost['id']}", self.app.bot.send_message.await_args.args[1])
        self.assertEqual(self.app.bot.send_message.await_count, 2)

    async def test_one_job_file_that_cannot_be_saved_does_not_stop_the_others(self):
        hermes_jobs.create(42, "c", {"parts": [{"text": "c"}]}, "kagent/hermes", source="alert")
        hermes_jobs.create(42, "b", {"parts": [{"text": "b"}]}, "kagent/hermes")
        ctx = SimpleNamespace(application=self.app)
        with patch.object(hermes_jobs, "update", side_effect=OSError("disk full")):
            self.assertIs(await hermes._resume_job(ctx), False)
        self.assertEqual(len(self.started), 1)
        await hermes._resume_job(ctx)
        self.assertEqual(len(self.started), 1)
        self.assertEqual(hermes_jobs.active()[0]["text"], "b")           # the other one is ended now


class HermesOwnTurns(unittest.IsolatedAsyncioTestCase):
    async def test_a_job_started_by_this_run_is_not_resumed_by_a_late_retry(self):
        with tempfile.TemporaryDirectory() as d, patch.object(hermes_jobs, "DIR", d), \
                patch.multiple(hermes, URL="http://h", OWNER_ID=42), \
                patch.multiple(hermes, _queues={}, _workers={}), \
                patch.object(hermes, "_run", new=AsyncMock(return_value=True)) as run:
            app = SimpleNamespace(chat_data={42: {}}, create_task=Mock(side_effect=lambda c: c.close()),
                                  bot=SimpleNamespace(send_message=AsyncMock()))
            await hermes._queued(app.bot, app, 42, app.chat_data[42], {"parts": [{"text": "new"}]})
            self.assertEqual(run.await_count, 1)
            self.assertEqual(len(hermes_jobs.active()), 1)               # still open on disk
            await hermes._resume_job(SimpleNamespace(application=app))
            app.create_task.assert_not_called()


if __name__ == "__main__":
    unittest.main()
