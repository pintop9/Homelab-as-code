"""🧹 Hermes in Telegram stays tidy: one card per job (edited, never a new box per turn), no echo
messages after a button press, lists that replace themselves, and old jobs and chats that expire."""
import asyncio
import os
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from telegram.error import BadRequest

import hermes
import hermes_jobs as jobs


class _Tmp(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.enterContext(patch.object(jobs, "DIR", self.dir.name))
        self.enterContext(patch.object(hermes, "CONVOS_STATE", os.path.join(self.dir.name, "c.json")))
        self.enterContext(patch.object(hermes, "OWNER_ID", 42))


def _bot(next_id=50):
    ids = iter(range(next_id, next_id + 100))
    return SimpleNamespace(
        send_message=AsyncMock(side_effect=lambda *a, **k: SimpleNamespace(
            message_id=next(ids), edit_text=AsyncMock(), reply_text=AsyncMock(), delete=AsyncMock())),
        edit_message_text=AsyncMock(), delete_message=AsyncMock(), send_chat_action=AsyncMock())


class Expiry(_Tmp):
    def test_finished_jobs_older_than_a_week_go(self):
        now = time.time()
        old = jobs.create(1, "old", None, "a")
        jobs.update(old["id"], state="done")
        new = jobs.create(1, "new", None, "a")
        jobs.update(new["id"], state="done")
        live = jobs.create(1, "live", None, "a")
        jobs.update(live["id"], state="waiting")
        j = jobs.get(old["id"])
        j["finished"] = now - 8 * 86400
        with open(os.path.join(self.dir.name, f"{old['id']}.json"), "w") as f:
            import json
            json.dump(j, f)
        jobs.prune(days=7, now=now)
        self.assertEqual(sorted(x["id"] for x in jobs.all_jobs()), sorted([new["id"], live["id"]]))

    def test_clear_finished_keeps_active(self):
        a = jobs.create(1, "a", None, "x")
        jobs.update(a["id"], state="running")
        for i in range(3):
            j = jobs.create(1, f"d{i}", None, "x")
            jobs.update(j["id"], state="failed")
        self.assertEqual(jobs.clear_finished(), 3)
        self.assertEqual([j["id"] for j in jobs.all_jobs()], [a["id"]])

    def test_conversations_older_than_a_week_drop_off(self):
        hermes._convos_save([
            {"ctx": "fresh", "agent": "kagent/hermes", "title": "new", "last": time.time()},
            {"ctx": "stale", "agent": "kagent/hermes", "title": "old", "last": time.time() - 8 * 86400}])
        self.assertEqual([c["ctx"] for c in hermes._convos_load()], ["fresh"])
        with patch.object(hermes, "CONVOS_DAYS", 0):
            self.assertEqual(len(hermes._convos_load()), 2)

    def test_waiting_job_nobody_answered_is_ended(self):
        j = jobs.create(1, "fix it", None, "x")
        jobs.update(j["id"], state="waiting")
        with patch.object(jobs.time, "time", return_value=time.time() + hermes.PENDING_TTL + 60):
            hermes._expire_waiting()
        self.assertEqual(jobs.get(j["id"])["state"], "interrupted")


class JobsPanel(_Tmp):
    def test_default_hides_alerts_and_old_jobs(self):
        mine = jobs.create(42, "why is plex slow", None, "kagent/hermes")
        jobs.update(mine["id"], state="done")
        alert = jobs.create(42, "AUTOMATIC ALERT", None, "kagent/hermes", source="alert")
        jobs.update(alert["id"], state="done")
        text, kb = hermes.jobs_view()
        self.assertIn(f"#{mine['id']}", text)
        self.assertNotIn(f"#{alert['id']}", text)
        self.assertIn("1 more hidden", text)
        datas = [b.callback_data for row in kb.inline_keyboard for b in row]
        self.assertIn("hm:j:a", datas)          # 👁 All
        self.assertIn("hm:j:k", datas)          # 🧹 Clear finished
        text, kb = hermes.jobs_view(show_all=True)
        self.assertIn(f"#{alert['id']}", text)

    def test_nothing_recent(self):
        j = jobs.create(42, "x", None, "a", source="alert")
        jobs.update(j["id"], state="done")
        self.assertIn("Nothing in the last 24 h", hermes.jobs_view()[0])


class Panel(_Tmp, unittest.IsolatedAsyncioTestCase):
    async def test_asking_again_replaces_the_list(self):
        bot, app = _bot(), SimpleNamespace(bot_data={})
        await hermes._panel(bot, app, 42, "list 1", None)
        await hermes._panel(bot, app, 42, "list 2", None)
        bot.delete_message.assert_awaited_once_with(42, 50)
        self.assertEqual(app.bot_data["hermes_panel"][42], 51)

    async def test_list_buttons_edit_in_place(self):
        jobs.update(jobs.create(42, "x", None, "a")["id"], state="done")
        q = SimpleNamespace(data="hm:j:a", answer=AsyncMock(), edit_message_text=AsyncMock(),
                            message=SimpleNamespace(chat_id=42, reply_text=AsyncMock()))
        update = SimpleNamespace(callback_query=q, effective_user=SimpleNamespace(id=42))
        context = SimpleNamespace(application=SimpleNamespace(bot_data={}), bot=_bot())
        await hermes.on_button(update, context)
        q.edit_message_text.assert_awaited_once()
        q.message.reply_text.assert_not_awaited()
        q.data = "hm:j:k"
        await hermes.on_button(update, context)
        self.assertEqual(jobs.all_jobs(), [])


class Card(_Tmp, unittest.IsolatedAsyncioTestCase):
    async def test_reply_is_the_card_and_the_turn_edits_it(self):
        bot = _bot()
        card = SimpleNamespace(message_id=9)
        ack = SimpleNamespace(reply_text=AsyncMock(return_value=card))
        app = SimpleNamespace(chat_data={42: {}}, bot_data={})
        seen = {}

        async def fake_run(b, a, chat_id, chat_data, msg, **kw):
            seen["job"] = kw["job"]
            p = hermes._Progress(bot, chat_id, kw["job"])
            await p.flush()                    # before HEARTBEAT: with a card it shows at once
            p.on_event("statusUpdate", {"status": {"message": {"parts": [
                {"data": {"name": "ssh_diagnose", "id": "c1", "args": {"check": "disk"}}}]}}})
            await p.flush(final=True)
            return True
        with patch.object(hermes, "_run", side_effect=fake_run):
            ok = await hermes._queued(bot, app, 42, app.chat_data[42], {"parts": [{"text": "disk?"}]},
                                      ack=ack)
        self.assertTrue(ok)
        jid = seen["job"]
        kb = ack.reply_text.await_args.kwargs["reply_markup"]
        self.assertEqual([b.callback_data for b in kb.inline_keyboard[0]], [f"hm:j:x{jid}", f"hm:j:n{jid}"])
        self.assertEqual(jobs.get(jid)["progress_msg"], 9)
        bot.send_message.assert_not_awaited()          # no second box
        self.assertEqual(bot.edit_message_text.await_args.kwargs["message_id"], 9)
        final = bot.edit_message_text.await_args.args[0]
        self.assertIn("1 step", final)
        self.assertIn("<blockquote expandable>", final)  # folded: steps one tap away
        self.assertIsNone(bot.edit_message_text.await_args.kwargs["reply_markup"])

    async def test_next_turn_keeps_the_card_and_its_steps(self):
        bot = _bot()
        j = jobs.create(42, "fix sonarr", None, "kagent/hermes")
        jobs.update(j["id"], progress_msg=9, steps=["⏳ checking logs", "👍 you allowed: restarting sonarr"])
        p = hermes._Progress(bot, 42, j["id"])
        self.assertEqual([s[1:] for s in p.steps], [["checking logs", "✅"],
                                                    ["you allowed: restarting sonarr", "👍"]])
        await p.flush(final=True)
        bot.send_message.assert_not_awaited()
        self.assertIn("2 steps", bot.edit_message_text.await_args.args[0])

    async def test_deleted_card_is_posted_again(self):
        bot = _bot()
        bot.edit_message_text.side_effect = BadRequest("Message to edit not found")
        j = jobs.create(42, "x", None, "a")
        jobs.update(j["id"], progress_msg=9)
        p = hermes._Progress(bot, 42, j["id"])
        await p.flush()
        bot.send_message.assert_awaited_once()
        self.assertEqual(jobs.get(j["id"])["progress_msg"], 50)

    async def test_not_modified_is_not_a_new_box(self):
        bot = _bot()
        bot.edit_message_text.side_effect = BadRequest("Message is not modified")
        j = jobs.create(42, "x", None, "a")
        jobs.update(j["id"], progress_msg=9)
        await hermes._Progress(bot, 42, j["id"]).flush()
        bot.send_message.assert_not_awaited()

    async def test_stopping_a_queued_job_folds_its_card(self):
        bot = _bot()
        j = jobs.create(42, "x", None, "a")
        jobs.update(j["id"], progress_msg=9)
        out = await hermes.cancel_job(j["id"], SimpleNamespace(bot=bot, bot_data={}))
        self.assertIn("Stopped", out)
        self.assertIn("You stopped", bot.edit_message_text.await_args.args[0])
        self.assertIsNone(bot.edit_message_text.await_args.kwargs["reply_markup"])


class Restart(_Tmp, unittest.IsolatedAsyncioTestCase):
    async def test_retry_keeps_the_card(self):
        j = jobs.create(42, "fix sonarr", None, "kagent/hermes")
        jobs.update(j["id"], state="failed", progress_msg=9, steps=["✅ checking logs"],
                    msg={"parts": [{"kind": "text", "text": "fix sonarr"}]})
        app = SimpleNamespace(bot=_bot(), chat_data={42: {}}, bot_data={},
                              create_task=Mock(side_effect=lambda c: c.close()))
        await hermes.retry_job(app, j["id"])
        saved = jobs.get(j["id"])
        self.assertEqual(saved["progress_msg"], 9)       # the retry edits the old card
        self.assertEqual(saved["steps"], [])
        self.assertEqual(hermes._Progress(app.bot, 42, j["id"]).card_id, 9)

    async def test_restart_does_not_bring_back_a_stale_approval(self):
        j = jobs.create(42, "fix it", None, "kagent/hermes")
        jobs.update(j["id"], state="waiting", task_id="t1")
        app = SimpleNamespace(bot=_bot(), chat_data={42: {}}, bot_data={},
                              create_task=Mock(side_effect=lambda c: c.close()))
        later = time.time() + hermes.PENDING_TTL + 60
        with patch.object(hermes, "URL", "http://x"), \
                patch.object(hermes.time, "time", return_value=later), \
                patch.object(jobs.time, "time", return_value=later):
            await hermes.resume_jobs(app)
        app.create_task.assert_not_called()
        self.assertEqual(jobs.get(j["id"])["state"], "interrupted")


class Presses(_Tmp, unittest.IsolatedAsyncioTestCase):
    def _press(self, data, bot_data):
        q = SimpleNamespace(data=data, answer=AsyncMock(), edit_message_reply_markup=AsyncMock(),
                            message=SimpleNamespace(chat_id=42, reply_text=AsyncMock(), delete=AsyncMock()))
        update = SimpleNamespace(callback_query=q, effective_user=SimpleNamespace(id=42))
        app = SimpleNamespace(bot_data=bot_data, create_task=Mock(side_effect=lambda c: c.close()))
        return q, update, SimpleNamespace(application=app, bot=_bot(), chat_data={})

    async def test_allow_removes_the_request_and_the_card_records_it(self):
        j = jobs.create(42, "fix sonarr", None, "kagent/hermes")
        jobs.update(j["id"], state="waiting", progress_msg=9, steps=["✅ checking logs"])
        pending = {"k": {"task_id": "t1", "ctx": "c1", "chat_id": 42, "ts": time.time(), "agent": "kagent/hermes",
                         "job": j["id"], "tools": [{"id": "x", "name": "restart_container",
                                                    "args": {"container": "sonarr"}}]}}
        q, update, context = self._press("hm:a:k", {"hermes_pending": pending})
        with patch.object(hermes, "_queued", Mock(side_effect=lambda *a, **k: asyncio.sleep(0))) as queued:
            await hermes.on_button(update, context)
        q.message.delete.assert_awaited_once()
        q.message.reply_text.assert_not_awaited()
        self.assertEqual(jobs.get(j["id"])["steps"][-1], "👍 you allowed: restarting sonarr")
        self.assertEqual(queued.call_args.kwargs["job"], j["id"])

    async def test_allow_still_goes_through_when_the_job_file_cannot_be_written(self):
        j = jobs.create(42, "fix sonarr", None, "kagent/hermes")
        jobs.update(j["id"], state="waiting", progress_msg=9)
        pending = {"k": {"task_id": "t1", "ctx": "c1", "chat_id": 42, "ts": time.time(), "agent": "kagent/hermes",
                         "job": j["id"], "tools": [{"id": "x", "name": "restart_container",
                                                    "args": {"container": "sonarr"}}]}}
        q, update, context = self._press("hm:a:k", {"hermes_pending": pending})
        with patch.object(hermes, "_queued", Mock(side_effect=lambda *a, **k: asyncio.sleep(0))) as queued, \
                patch.object(jobs, "save", side_effect=OSError("disk full")):
            await hermes.on_button(update, context)
        self.assertEqual(queued.call_args.kwargs["job"], j["id"])   # your ✅ still reaches Hermes

    async def test_yes_goes_on_with_the_same_job_and_no_echo(self):
        j = jobs.create(42, "plex slow", None, "kagent/hermes")
        jobs.update(j["id"], state="done", progress_msg=9, started=1.0, finished=2.0)
        yn = {"k": {"ctx": "c1", "chat_id": 42, "ts": time.time(), "agent": "kagent/hermes", "job": j["id"]}}
        q, update, context = self._press("hm:y:k", {"hermes_yn": yn})
        with patch.object(hermes, "_queued", Mock(side_effect=lambda *a, **k: asyncio.sleep(0))) as queued:
            await hermes.on_button(update, context)
        q.message.reply_text.assert_not_awaited()
        kb = q.edit_message_reply_markup.await_args.args[0]
        self.assertEqual(kb.inline_keyboard[0][0].text, "👉 Yes, go ahead")
        self.assertEqual(kb.inline_keyboard[0][0].callback_data, "hm:z:")
        self.assertEqual(queued.call_args.kwargs["job"], j["id"])
        saved = jobs.get(j["id"])
        self.assertEqual(saved["state"], "queued")
        self.assertIsNone(saved["started"])          # its clock and time budget start again

    async def test_pressed_button_does_nothing(self):
        q, update, context = self._press("hm:z:", {})
        await hermes.on_button(update, context)
        q.answer.assert_awaited_once_with()


if __name__ == "__main__":
    unittest.main()
