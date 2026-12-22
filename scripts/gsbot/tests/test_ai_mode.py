import json
import os
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from telegram.ext import ApplicationHandlerStop

import ai_mode
import hermes
import local_ai


def _update(text="hello", user=42, chat=7):
    msg = SimpleNamespace(text=text, chat_id=chat, from_user=SimpleNamespace(id=user),
                          reply_text=AsyncMock())
    return SimpleNamespace(message=msg, effective_user=msg.from_user,
                           effective_chat=SimpleNamespace(id=chat))


class AiModeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.state = os.path.join(self.enterContext(tempfile.TemporaryDirectory()), "ai_mode_state.json")
        self.enterContext(patch.multiple(ai_mode, OWNER_ID=42, IDLE_SECONDS=1800, _modes={}, _stale={},
                                         STATE_FILE=self.state))
        self.n = 100
        def _sent(*a, **k):
            self.n += 1
            return SimpleNamespace(message_id=self.n)
        self.bot = SimpleNamespace(send_message=AsyncMock(side_effect=_sent), pin_chat_message=AsyncMock(),
                                   unpin_chat_message=AsyncMock(), edit_message_text=AsyncMock(),
                                   delete_message=AsyncMock())
        self.app = SimpleNamespace(create_task=Mock(side_effect=lambda c: c.close()), bot_data={})
        self.chat_data = {}

    def ctx(self):
        return SimpleNamespace(bot=self.bot, application=self.app, chat_data=self.chat_data)

    async def test_status_bar_pinned_once_and_switch_closes_old_one(self):
        await ai_mode.enter(self.bot, 7, "ai", self.chat_data)
        await ai_mode.enter(self.bot, 7, "ai", self.chat_data)
        self.assertEqual(self.bot.send_message.await_count, 1)
        self.assertIn("Local AI chat", self.bot.send_message.await_args.args[1])
        self.bot.pin_chat_message.assert_awaited_once_with(7, 101, disable_notification=True)
        await ai_mode.enter(self.bot, 7, "hermes", self.chat_data)
        self.bot.unpin_chat_message.assert_awaited_once_with(7, message_id=101)
        self.assertIn("switched to", self.bot.edit_message_text.await_args.args[0])
        self.assertEqual(ai_mode.current(7), "hermes")
        self.assertEqual(ai_mode._modes[7]["bar"], 102)

    async def test_switch_and_keep_buttons(self):
        await ai_mode.enter(self.bot, 7, "ai", self.chat_data)
        q = SimpleNamespace(data="am:s:hermes", answer=AsyncMock(), message=SimpleNamespace(chat_id=7))
        upd = SimpleNamespace(callback_query=q, effective_user=SimpleNamespace(id=42),
                              effective_chat=SimpleNamespace(id=7))
        await ai_mode.on_callback(upd, self.ctx())
        self.assertEqual(ai_mode.current(7), "hermes")
        ai_mode._modes[7]["last"] -= 1700
        await ai_mode.idle_job(self.ctx())
        self.assertIn("ends in", self.bot.send_message.await_args.args[1])
        warn = ai_mode._modes[7]["warn"]
        q.data = "am:k"
        await ai_mode.on_callback(upd, self.ctx())
        self.assertGreater(ai_mode._modes[7]["last"], time.time() - 5)
        self.bot.delete_message.assert_awaited_with(7, warn)
        self.assertIsNone(ai_mode._modes[7]["warn"])

    async def test_label_only_while_chat_on(self):
        self.assertEqual(ai_mode.label(7), "")
        await ai_mode.enter(self.bot, 7, "ai")
        self.assertEqual(ai_mode.label(7), "🧠 ")

    async def test_plain_text_goes_to_local_ai(self):
        await ai_mode.enter(self.bot, 7, "ai")
        with patch.object(local_ai, "_answer", Mock(return_value=AsyncMock()())) as answer:
            with self.assertRaises(ApplicationHandlerStop):
                await ai_mode.on_text(_update("and then?"), self.ctx())
        answer.assert_called_once_with(self.bot, 7, self.chat_data, "and then?")

    async def test_plain_text_continues_hermes_context(self):
        self.chat_data["hermes_ctx"] = "ctx-1"
        await ai_mode.enter(self.bot, 7, "hermes")
        with patch.object(hermes, "_queued", Mock(return_value=AsyncMock()())) as queued:
            with self.assertRaises(ApplicationHandlerStop):
                await ai_mode.on_text(_update("check sonarr"), self.ctx())
        build = queued.call_args.args[4]
        self.assertEqual(build()["contextId"], "ctx-1")

    async def test_pending_hermes_question_is_answered(self):
        self.app.bot_data["hermes_asks"] = {"k1": {"task_id": "t", "ctx": "c", "id": "q",
                                                   "qs": [{"question": "which?"}], "ts": time.time()}}
        self.chat_data["hermes_ask"] = "k1"
        await ai_mode.enter(self.bot, 7, "hermes")
        with patch.object(hermes, "_queued", Mock(return_value=AsyncMock()())) as queued:
            with self.assertRaises(ApplicationHandlerStop):
                await ai_mode.on_text(_update("the second"), self.ctx())
        msg = queued.call_args.args[4]
        self.assertEqual(msg["taskId"], "t")
        self.assertNotIn("hermes_ask", self.chat_data)

    async def test_filter_owner_only_and_idle_timeout(self):
        f = ai_mode._InMode()
        await ai_mode.enter(self.bot, 7, "ai")
        self.assertTrue(f.filter(_update().message))
        self.assertFalse(f.filter(_update(user=99).message))
        ai_mode._modes[7]["last"] -= 3600
        self.assertFalse(f.filter(_update().message))
        await ai_mode.idle_job(self.ctx())
        self.assertNotIn(7, ai_mode._modes)
        self.assertIn("idle", self.bot.send_message.await_args.args[1])

    async def test_any_owner_update_refreshes_idle_timer(self):
        # Replies to Hermes and its approval buttons are handled before on_text; they still count.
        await ai_mode.enter(self.bot, 7, "hermes")
        ai_mode._modes[7]["last"] -= 1700
        await ai_mode.touch(_update(user=99), self.ctx())          # not the owner: no refresh
        self.assertLess(ai_mode._modes[7]["last"], time.time() - 1600)
        await ai_mode.touch(_update(), self.ctx())
        self.assertGreater(ai_mode._modes[7]["last"], time.time() - 5)
        ai_mode._modes[7]["last"] -= 3600                          # already idle: not revived
        await ai_mode.touch(_update(), self.ctx())
        self.assertIsNone(ai_mode.current(7))

    async def test_exit_closes_status_bar(self):
        await ai_mode.enter(self.bot, 7, "hermes")
        upd = _update("/exit")
        await ai_mode.exit_cmd(upd, self.ctx())
        self.assertIn("Hermes chat off", upd.message.reply_text.await_args.args[0])
        self.assertIsNone(ai_mode.current(7))
        self.bot.unpin_chat_message.assert_awaited_once_with(7, message_id=101)
        self.assertIsNone(self.bot.edit_message_text.await_args.kwargs["reply_markup"])

    def saved(self):
        with open(self.state) as f:
            return json.load(f)

    async def test_pinned_bar_id_is_saved_and_cleared(self):
        await ai_mode.enter(self.bot, 7, "hermes")
        self.assertEqual(self.saved(), {"7": {"mode": "hermes", "bar": 101}})
        await ai_mode.leave(self.bot, 7)
        self.assertEqual(self.saved(), {})

    async def test_idle_expiry_unpins_without_exit(self):
        await ai_mode.enter(self.bot, 7, "ai")
        ai_mode._modes[7]["last"] -= 3600
        await ai_mode.idle_job(self.ctx())
        self.bot.unpin_chat_message.assert_awaited_once_with(7, message_id=101)
        self.assertIn("idle", self.bot.edit_message_text.await_args.args[0])
        self.assertEqual(self.saved(), {})

    async def test_restart_unpins_bar_left_by_previous_run(self):
        await ai_mode.enter(self.bot, 7, "hermes")
        ai_mode._modes[7]["last"] -= 1700
        await ai_mode.idle_job(self.ctx())                     # idle note 102 is up too
        ai_mode._modes.clear()                                  # bot restarts: memory is gone
        app = SimpleNamespace(add_handler=Mock(), job_queue=Mock())
        ai_mode.register(app)
        self.assertEqual(ai_mode._stale, {7: {"mode": "hermes", "bar": 101, "warn": 102}})
        job = app.job_queue.run_once.call_args.args[0]
        await job(self.ctx())
        self.bot.unpin_chat_message.assert_awaited_once_with(7, message_id=101)
        self.bot.delete_message.assert_awaited_once_with(7, 102)
        self.assertIn("bot restarted", self.bot.edit_message_text.await_args.args[0])
        self.assertIsNone(self.bot.edit_message_text.await_args.kwargs["reply_markup"])
        self.assertEqual(ai_mode._stale, {})
        self.assertEqual(self.saved(), {})

    async def test_no_old_pins_no_cleanup_job(self):
        app = SimpleNamespace(add_handler=Mock(), job_queue=Mock())
        ai_mode.register(app)
        app.job_queue.run_once.assert_not_called()
        app.job_queue.run_repeating.assert_called_once()

    async def test_without_job_queue_next_message_cleans_up(self):
        with open(self.state, "w") as f:
            json.dump({"7": {"mode": "ai", "bar": 55}}, f)
        ai_mode.register(SimpleNamespace(add_handler=Mock(), job_queue=None))
        await ai_mode.touch(_update(user=99), self.ctx())        # not the owner: nothing happens
        self.bot.unpin_chat_message.assert_not_awaited()
        await ai_mode.touch(_update(), self.ctx())
        self.bot.unpin_chat_message.assert_awaited_once_with(7, message_id=55)
        self.assertEqual(self.saved(), {})
        await ai_mode.enter(self.bot, 7, "ai")                  # an idle chat ends on the next update
        ai_mode._modes[7]["last"] -= 3600
        await ai_mode.touch(_update(), self.ctx())
        self.bot.unpin_chat_message.assert_awaited_with(7, message_id=101)
        self.assertNotIn(7, ai_mode._modes)
        self.assertIn("idle minutes", self.bot.send_message.await_args.args[1])

    def test_bad_state_file_is_ignored(self):
        with open(self.state, "w") as f:
            f.write("not json")
        self.assertEqual(ai_mode._load(), {})


class HermesChatBarTests(unittest.IsolatedAsyncioTestCase):
    """Hermes chat's pinned bar: agent · model, context meter, 🔁 other agent / 🆕 New / 🚪 Exit."""

    TABLE = [("kagent/hermes", "qwen3:8b", 16384), ("kagent/coder", "qwen3.5:9b", 24576)]

    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.multiple(ai_mode, OWNER_ID=42, IDLE_SECONDS=1800, _modes={}, _stale={},
                                         STATE_FILE=os.path.join(tmp, "ai_mode_state.json")))
        self.enterContext(patch.multiple(hermes, AGENT="kagent/hermes",
                                         AGENT_STATE=os.path.join(tmp, "hermes_agent_state.json")))
        self.enterContext(patch.dict(hermes._chosen, {"agent": None}))
        self.enterContext(patch.object(hermes, "_agent_table", return_value=self.TABLE))
        self.bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=201)),
                                   pin_chat_message=AsyncMock(), unpin_chat_message=AsyncMock(),
                                   edit_message_text=AsyncMock(), delete_message=AsyncMock())
        self.chat_data = {}
        self.app = SimpleNamespace(bot_data={}, chat_data={7: self.chat_data})

    def _press(self, data):
        q = SimpleNamespace(data=data, answer=AsyncMock(), message=SimpleNamespace(chat_id=7))
        upd = SimpleNamespace(callback_query=q, effective_user=SimpleNamespace(id=42),
                              effective_chat=SimpleNamespace(id=7))
        return q, upd, SimpleNamespace(bot=self.bot, application=self.app, chat_data=self.chat_data)

    @staticmethod
    def _buttons(kb):
        return [(b.text, b.callback_data) for b in kb.inline_keyboard[0]]

    async def test_bar_shows_agent_model_and_buttons(self):
        await ai_mode.enter(self.bot, 7, "hermes", self.chat_data)
        text = self.bot.send_message.await_args.args[1]
        self.assertIn("🤖 Hermes · qwen3:8b", text)
        self.assertIn("new conversation", text)
        self.assertIn("Alerts go to Hermes", text)
        rows = self.bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard
        self.assertEqual([[(b.text, b.callback_data) for b in r] for r in rows],
                         [[("🔁 Coder · qwen3.5:9b", "am:a:1")],
                          [("🆕 New", "am:n"), ("💬 Chats", "hm:v:l"), ("🚪 Exit", "am:x")]])

    async def test_context_meter_after_a_reply(self):
        await ai_mode.enter(self.bot, 7, "hermes", self.chat_data)
        self.chat_data.update(hermes_ctx="c1", hermes_used=8192, hermes_used_agent="kagent/hermes")
        await ai_mode.refresh(self.bot, 7, self.chat_data)
        self.assertIn("context 8,192 / 16,384 (50%)", self.bot.edit_message_text.await_args.args[0])
        self.assertEqual(self.bot.edit_message_text.await_args.kwargs["message_id"], 201)
        await ai_mode.refresh(self.bot, 7, self.chat_data)          # nothing changed: no second edit
        self.assertEqual(self.bot.edit_message_text.await_count, 1)

    async def test_new_button_starts_a_fresh_conversation(self):
        await ai_mode.enter(self.bot, 7, "hermes", self.chat_data)
        self.chat_data.update(hermes_ctx="c1", hermes_ask="k", hermes_used=9000, hermes_used_agent="kagent/hermes")
        q, upd, ctx = self._press("am:n")
        await ai_mode.on_callback(upd, ctx)
        self.assertEqual(self.chat_data, {})
        q.answer.assert_awaited_with("New conversation")
        self.assertIn("new conversation", self.bot.edit_message_text.await_args.args[0])

    async def test_switch_button_moves_to_the_other_agent(self):
        await ai_mode.enter(self.bot, 7, "hermes", self.chat_data)
        self.chat_data["hermes_ctx"] = "c1"
        q, upd, ctx = self._press("am:a:1")
        await ai_mode.on_callback(upd, ctx)
        self.assertEqual(hermes.current_agent(), "kagent/coder")
        self.assertNotIn("hermes_ctx", self.chat_data)
        q.answer.assert_awaited_with("Switched to Coder · qwen3.5:9b", show_alert=False)
        text = self.bot.edit_message_text.await_args.args[0]
        self.assertIn("🤖 Coder · qwen3.5:9b", text)
        self.assertIn("Alerts go to Hermes", text)
        self.assertEqual(self._buttons(self.bot.edit_message_text.await_args.kwargs["reply_markup"])[0],
                         ("🔁 Hermes · qwen3:8b", "am:a:0"))

    async def test_switch_refused_while_answering(self):
        await ai_mode.enter(self.bot, 7, "hermes", self.chat_data)
        q, upd, ctx = self._press("am:a:1")
        with patch.object(hermes, "_running", {7}):
            await ai_mode.on_callback(upd, ctx)
        self.assertEqual(hermes.current_agent(), "kagent/hermes")
        self.assertIn("still answering", q.answer.await_args.args[0])

    async def test_plain_bar_when_agent_info_is_unavailable(self):
        with patch.object(hermes, "bar_info", side_effect=RuntimeError("no manifests")):
            await ai_mode.enter(self.bot, 7, "hermes", self.chat_data)
        self.assertIn("Hermes chat", self.bot.send_message.await_args.args[1])
        self.assertEqual(self._buttons(self.bot.send_message.await_args.kwargs["reply_markup"])[-1],
                         ("🚪 Exit", "am:x"))


if __name__ == "__main__":
    unittest.main()
