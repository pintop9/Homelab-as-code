import json
import re
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import hermes


class HermesProtocolTests(unittest.TestCase):
    def test_approval_message_keeps_task_and_context(self):
        decision = {"approvals": [{"id": "request-1", "approved": True}]}
        message = hermes._message(None, "conversation-1", "task-1", decision)

        self.assertEqual(message["contextId"], "conversation-1")
        self.assertEqual(message["taskId"], "task-1")
        self.assertEqual(message["metadata"], {hermes.HITL: decision})
        self.assertEqual(message["parts"], [{"text": "Approved"}])

    def test_unsupported_stream_falls_back_and_stays_on_plain_rpc(self):
        message = hermes._message("hello", None)
        send = Mock(return_value={"id": "task-1"})
        with (
            patch.object(hermes, "_stream_ok", True),
            patch.object(hermes, "_stream", side_effect=hermes.StreamUnsupported("unsupported")) as stream,
            patch.object(hermes, "_send", send),
        ):
            self.assertEqual(hermes._turn(message, 5, Mock()), {"id": "task-1"})
            self.assertEqual(hermes._turn(message, 5, Mock()), {"id": "task-1"})

        stream.assert_called_once()
        self.assertEqual(send.call_count, 2)
        send.assert_called_with(message, 5)


class HermesTelegramTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.chat_data = {"hermes_ctx": "owner-conversation"}
        self.app = SimpleNamespace(bot=object(), chat_data={42: self.chat_data})
        self.enterContext(patch.multiple(hermes, OWNER_ID=42, URL="http://hermes.test"))

    async def test_background_alerts_preserve_owner_conversation(self):
        async def finish_alert(bot, app, chat_id, chat_data, message, **kwargs):
            self.assertEqual(chat_id, 42)
            self.assertNotIn("contextId", message)
            chat_data["hermes_ctx"] = "alert-conversation"
            return True

        async def run_inline(function, *args):
            return function(*args)

        with (
            patch.object(hermes.asyncio, "to_thread", side_effect=run_inline),
            patch.object(hermes, "is_up", return_value=True),
            patch.object(hermes, "_say", new_callable=AsyncMock),
            patch.object(hermes, "_evidence", return_value="service stopped"),
            patch.object(hermes, "_queued", side_effect=finish_alert) as queued,
        ):
            for kind in ("hermes_media", "hermes_crash"):
                with self.subTest(kind=kind):
                    self.assertTrue(await hermes._investigate_one(self.app, kind, "watcher event"))
                    self.assertEqual(self.chat_data["hermes_ctx"], "owner-conversation")

        self.assertEqual(queued.await_count, 2)

    async def test_new_conversation_clears_pending_question_and_context(self):
        self.chat_data["hermes_ask"] = "pending-question"
        reply = AsyncMock()
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=42),
            effective_chat=SimpleNamespace(id=42),
            message=SimpleNamespace(reply_text=reply),
        )
        context = SimpleNamespace(args=["new"], chat_data=self.chat_data, bot=AsyncMock())

        await hermes.hermes_cmd(update, context)

        self.assertEqual(self.chat_data, {})
        reply.assert_awaited_once()
        self.assertIn("New Hermes conversation", reply.await_args.args[0])

    async def test_non_owner_cannot_reset_conversation(self):
        reply = AsyncMock()
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=99),
            effective_chat=SimpleNamespace(id=42),
            message=SimpleNamespace(reply_text=reply),
        )
        context = SimpleNamespace(args=["new"], chat_data=self.chat_data, bot=AsyncMock())

        await hermes.hermes_cmd(update, context)

        self.assertEqual(self.chat_data["hermes_ctx"], "owner-conversation")
        reply.assert_not_awaited()


class HermesModelSwitchTests(unittest.IsolatedAsyncioTestCase):
    """/hermes status: which Hermes (model) gets the messages, and switching between them."""

    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = f"{self.tmp.name}/hermes_agent_state.json"
        self.enterContext(patch.multiple(hermes, OWNER_ID=42, URL="http://hermes.test:8083",
                                         AGENT="kagent/hermes", AGENT_STATE=self.state))
        self.enterContext(patch.dict(hermes._chosen, {"agent": None}))
        self.chat_data = {"hermes_ctx": "conversation-1", "hermes_ask": "ask-1"}
        self.app = SimpleNamespace(chat_data={42: self.chat_data},
                                   bot_data={"hermes_pending": {"k": 1}, "hermes_msgs": {1: 2},
                                             "hermes_del": {"t": 3}})

    def test_agents_follow_the_manifests_in_git(self):
        ags = dict(hermes.agents())
        self.assertIn("kagent/hermes", ags)
        self.assertIn("kagent/coder", ags)
        self.assertNotEqual(ags["kagent/hermes"], "?")
        self.assertNotEqual(ags["kagent/coder"], "?")
        self.assertEqual(hermes.agents()[0][0], "kagent/hermes")
        self.assertEqual(hermes._who("kagent/coder"), "Coder")
        self.assertEqual(hermes._who("kagent/hermes"), "Hermes")

    def test_choice_is_kept_and_a_removed_agent_falls_back(self):
        self.assertEqual(hermes.current_agent(), "kagent/hermes")
        hermes.set_agent("kagent/coder")
        hermes._chosen["agent"] = None                       # as after a bot restart
        self.assertEqual(hermes.current_agent(), "kagent/coder")
        self.assertEqual(hermes._endpoint(), "http://hermes.test:8083/agents/kagent/coder")
        hermes.set_agent("kagent/gone")
        hermes._chosen["agent"] = None
        self.assertEqual(hermes.current_agent(), "kagent/hermes")

    def test_ollama_address_defaults_to_hermes_host(self):
        self.assertEqual(hermes._ollama_from("http://192.168.1.2:8083"), "http://192.168.1.2:11434")
        self.assertEqual(hermes._ollama_from("http://pc.lan"), "http://pc.lan:11434")
        self.assertEqual(hermes._ollama_from(""), "")

    def test_status_marks_the_one_in_use_and_offers_the_others(self):
        hermes.set_agent("kagent/coder")
        ags = [("kagent/hermes", "qwen3:8b"), ("kagent/coder", "qwen3.5:9b")]
        text, kb = hermes._status_view(ags, [True, True], ["qwen3.5:9b (6.5 GB, 85% on GPU)"])
        self.assertIn("👉 Coder (coder) · qwen3.5:9b", text)
        self.assertIn("▫️ Hermes (hermes) · qwen3:8b", text)
        self.assertIn("Automatic alerts always go to hermes", text)
        self.assertIn("85% on GPU", text)
        buttons = kb.inline_keyboard[0]
        self.assertEqual([b.text for b in buttons], ["Hermes · qwen3:8b", "✅ Coder · qwen3.5:9b"])
        self.assertEqual([b.callback_data for b in buttons], ["hm:m:0", "hm:m:1"])
        text, _ = hermes._status_view(ags, [False, False], None)
        self.assertIn("not reachable", text)
        self.assertIn("Ollama on the PC: no answer", text)

    def _press(self, data, user=42):
        q = SimpleNamespace(data=data, answer=AsyncMock(), edit_message_text=AsyncMock())
        update = SimpleNamespace(callback_query=q, effective_user=SimpleNamespace(id=user))
        context = SimpleNamespace(application=self.app, bot=AsyncMock())
        return q, update, context

    async def test_switch_saves_choice_and_starts_fresh(self):
        ags = [("kagent/hermes", "qwen3:8b"), ("kagent/coder", "qwen3.5:9b")]
        q, update, context = self._press("hm:m:1")
        with (patch.object(hermes, "agents", return_value=ags),
              patch.object(hermes, "_status_now", AsyncMock(return_value=("status", None)))):
            await hermes.on_button(update, context)
        self.assertEqual(hermes.current_agent(), "kagent/coder")
        self.assertNotIn("hermes_ctx", self.chat_data)
        self.assertNotIn("hermes_ask", self.chat_data)
        # open buttons and replies remember their own agent, so they are kept
        self.assertIn("hermes_pending", self.app.bot_data)
        self.assertIn("hermes_msgs", self.app.bot_data)
        q.answer.assert_awaited_with("Switched to Coder · qwen3.5:9b", show_alert=False)
        q.edit_message_text.assert_awaited_once()

    async def test_turn_goes_to_its_agent(self):
        hermes.set_agent("kagent/coder")
        seen = []

        async def fake_turn(*a, **kw):
            seen.append(hermes._endpoint())
            return True

        with patch.object(hermes, "_run_turn", fake_turn):
            await hermes._run(None, self.app, 42, {}, {}, agent="kagent/hermes")
            await hermes._run(None, self.app, 42, {}, {})
        self.assertEqual(seen, ["http://hermes.test:8083/agents/kagent/hermes",
                                "http://hermes.test:8083/agents/kagent/coder"])
        self.assertEqual(hermes._TURN_AGENT.get(), "")          # reset after the turn

    async def test_alerts_always_go_to_the_ops_agent(self):
        hermes.set_agent("kagent/coder")
        queued = AsyncMock(return_value=True)
        bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=1)))
        app = SimpleNamespace(bot=bot, bot_data={}, chat_data={})
        with (patch.object(hermes, "is_up", return_value=True) as up,
              patch.object(hermes, "_evidence", return_value="data"),
              patch.object(hermes, "_say", AsyncMock()),
              patch.object(hermes, "_queued", queued)):
            await hermes._investigate_one(app, "hermes_crash", "sonarr restarted")
        up.assert_called_with("kagent/hermes")
        self.assertEqual(queued.await_args.kwargs["agent"], "kagent/hermes")

    async def test_approval_resumes_with_the_agent_that_asked(self):
        hermes.set_agent("kagent/hermes")                  # switched back since the coder asked
        self.app.bot_data["hermes_pending"] = {"k1": {
            "task_id": "t1", "ctx": "c1", "chat_id": 42, "tools": [{"id": "x", "name": "open_pr"}],
            "ts": hermes.time.time(), "t0": 0, "agent": "kagent/coder"}}
        self.app.create_task = Mock()
        q, update, context = self._press("hm:a:k1")
        q.edit_message_reply_markup = AsyncMock()
        q.message = SimpleNamespace(reply_text=AsyncMock())
        context.bot = object()
        context.chat_data = self.chat_data
        with patch.object(hermes, "_queued", Mock(return_value=None)) as queued:
            await hermes.on_button(update, context)
        self.assertEqual(queued.call_args.kwargs["agent"], "kagent/coder")
        q.message.reply_text.assert_not_awaited()          # no "✅ Allowed" echo message
        kb = q.edit_message_reply_markup.await_args.args[0]  # no job card here: an inert button says it
        self.assertEqual(kb.inline_keyboard[0][0].text, "✅ Allowed")

    async def test_no_switch_while_hermes_is_answering(self):
        ags = [("kagent/hermes", "qwen3:8b"), ("kagent/coder", "qwen3.5:9b")]
        q, update, context = self._press("hm:m:1")
        with (patch.object(hermes, "agents", return_value=ags), patch.object(hermes, "_running", {42})):
            await hermes.on_button(update, context)
        self.assertEqual(hermes.current_agent(), "kagent/hermes")
        self.assertEqual(self.chat_data["hermes_ctx"], "conversation-1")
        self.assertIn("still answering", q.answer.await_args.args[0])

    async def test_non_owner_cannot_switch(self):
        q, update, context = self._press("hm:m:1", user=99)
        await hermes.on_button(update, context)
        self.assertEqual(hermes.current_agent(), "kagent/hermes")
        q.answer.assert_awaited_with("Not allowed.")


class HermesFullContextTests(unittest.TestCase):
    """A reply that used the whole context window comes back empty or cut: the bot says so."""

    TABLE = [("kagent/hermes", "qwen3.5:9b", 24576), ("kagent/coder", "qwen3.5:9b", 24576)]

    @staticmethod
    def _task(total, text=""):
        meta = {"kagent.dev/a2a/usage": {"promptTokenCount": total - 40, "candidatesTokenCount": 40,
                                         "totalTokenCount": total}}
        parts = [{"text": text}] if text else []
        return {"artifacts": [{"metadata": meta, "parts": parts}], "status": {"state": "completed"}}

    def test_context_sizes_come_from_the_manifests(self):
        table = {a: c for a, _, c in hermes._agent_table()}
        self.assertEqual(table["kagent/hermes"], 24576)
        self.assertEqual(table["kagent/coder"], 24576)

    def test_full_window_is_reported(self):
        with patch.object(hermes, "_agent_table", return_value=self.TABLE):
            note = hermes._full_note(self._task(24576), "kagent/coder")
            self.assertIn("24,576 of 24,576 tokens", note)
            self.assertIn("/hermes new", note)
            self.assertEqual(hermes._full_note(self._task(9000, "fine"), "kagent/coder"), "")
            # the same count is full for Hermes too, never for an agent without num_ctx
            self.assertNotEqual(hermes._full_note(self._task(24576), "kagent/hermes"), "")
            self.assertEqual(hermes._full_note(self._task(24576), "kagent/other"), "")

    def test_usage_read_from_status_message_too(self):
        task = {"artifacts": [], "status": {"message": {"metadata": {
            "kagent.dev/a2a/usage": {"totalTokenCount": 16384}}}}}
        self.assertEqual(hermes._usage_total(task), 16384)
        self.assertEqual(hermes._usage_total({"artifacts": [{"metadata": {}}]}), 0)

    def test_reply_hint_names_the_agent_and_is_recognized_for_both(self):
        bot = SimpleNamespace(is_bot=True, id=7)
        for who in ("Hermes", "Coder"):
            hint = hermes.REPLY_HINT.format(who=who)
            m = SimpleNamespace(from_user=bot, text=f"some answer\n{hint}", caption=None)
            self.assertTrue(hermes._is_hermes_msg(m, 7))
            self.assertNotIn(hint, hermes._with_quote("ok", m))

    def test_progress_header_names_the_turns_agent(self):
        tok = hermes._TURN_AGENT.set("kagent/coder")
        try:
            self.assertEqual(hermes._Progress(None, 1).who, "Coder")
        finally:
            hermes._TURN_AGENT.reset(tok)
        with patch.object(hermes, "current_agent", return_value="kagent/hermes"):
            self.assertEqual(hermes._Progress(None, 1).who, "Hermes")


class HermesConversationsTests(unittest.IsolatedAsyncioTestCase):
    """/hermes chats: the owner's recent conversations, to resume (switching agent) or drop."""

    TABLE = [("kagent/hermes", "qwen3:8b", 16384), ("kagent/coder", "qwen3.5:9b", 24576)]

    def setUp(self):
        import os
        import tempfile
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.multiple(hermes, OWNER_ID=42, AGENT="kagent/hermes",
                                         AGENT_STATE=os.path.join(tmp, "agent.json"),
                                         CONVOS_STATE=os.path.join(tmp, "convos.json")))
        self.enterContext(patch.dict(hermes._chosen, {"agent": None}))
        self.enterContext(patch.object(hermes, "_agent_table", return_value=self.TABLE))
        self.chat_data = {}
        self.app = SimpleNamespace(bot_data={}, chat_data={7: self.chat_data})

    @staticmethod
    def _task(ctx, text):
        return {"contextId": ctx, "history": [{"role": "ROLE_AGENT", "parts": [{"text": "hi"}]},
                                              {"role": "ROLE_USER", "parts": [{"text": text}]}]}

    def test_titles_newest_first_and_kept(self):
        hermes.note_conversation(self._task("ctx-aaaaaaaaaaaa1", "why is sonarr stuck"), "kagent/hermes", 900)
        hermes.note_conversation(self._task("ctx-bbbbbbbbbbbb2", "fix /logs please"), "kagent/coder", 5000)
        hermes.note_conversation(self._task("ctx-aaaaaaaaaaaa1", "a later message"), "kagent/hermes", 2400)
        convos = hermes._convos_load()
        self.assertEqual([c["ctx"] for c in convos], ["ctx-aaaaaaaaaaaa1", "ctx-bbbbbbbbbbbb2"])
        self.assertEqual(convos[0]["title"], "why is sonarr stuck")      # the first message stays the title
        self.assertEqual(convos[0]["used"], 2400)

    def test_reply_title_is_the_reply_and_list_is_capped(self):
        quoted = 'The owner is replying to Hermes:\n"""\nold answer\n"""\n\nHis reply: restart it'
        hermes.note_conversation(self._task("ctx-r", quoted), "kagent/hermes", 1)
        self.assertEqual(hermes._convos_load()[0]["title"], "restart it")
        for i in range(hermes.CONVOS_MAX + 5):
            hermes.note_conversation(self._task(f"ctx-{i}", f"q{i}"), "kagent/hermes", 1)
        self.assertEqual(len(hermes._convos_load()), hermes.CONVOS_MAX)

    def test_view_marks_the_open_one(self):
        hermes.note_conversation(self._task("ctx-aaaaaaaaaaaa1", "why is sonarr stuck"), "kagent/hermes", 8192)
        self.chat_data["hermes_ctx"] = "ctx-aaaaaaaaaaaa1"
        text, kb = hermes.conversations_view(self.chat_data)
        self.assertIn("👉 why is sonarr stuck", text)
        self.assertIn("Hermes · qwen3:8b", text)
        self.assertIn("50% full", text)
        self.assertEqual(kb.inline_keyboard[0][0].callback_data, "hm:v:rctx-aaaaaaaa")
        self.assertEqual(kb.inline_keyboard[0][1].callback_data, "hm:v:dctx-aaaaaaaa")
        self.assertTrue(hermes.remove_conversation("ctx-aaaaaaaa"))
        self.assertIn("No saved conversations", hermes.conversations_view({})[0])

    def test_resume_same_agent_and_other_agent(self):
        hermes.note_conversation(self._task("ctx-hermes-0001", "disk full?"), "kagent/hermes", 3000)
        hermes.note_conversation(self._task("ctx-coder-00002", "fix /logs"), "kagent/coder", 6000)
        ok, note = hermes.resume_conversation(self.app, self.chat_data, "ctx-hermes-0")
        self.assertTrue(ok)
        self.assertEqual(self.chat_data["hermes_ctx"], "ctx-hermes-0001")
        self.assertEqual(hermes.current_agent(), "kagent/hermes")
        ok, note = hermes.resume_conversation(self.app, self.chat_data, "ctx-coder-0")
        self.assertTrue(ok, note)
        self.assertEqual(hermes.current_agent(), "kagent/coder")
        self.assertEqual(self.chat_data["hermes_ctx"], "ctx-coder-00002")
        self.assertEqual(self.chat_data["hermes_used"], 6000)
        self.assertIn("fix /logs", note)

    def test_resume_refused_while_answering_or_unknown(self):
        hermes.note_conversation(self._task("ctx-coder-00002", "fix /logs"), "kagent/coder", 6000)
        with patch.object(hermes, "_running", {7}):
            ok, note = hermes.resume_conversation(self.app, self.chat_data, "ctx-coder-0")
        self.assertFalse(ok)
        self.assertIn("still answering", note)
        self.assertEqual(hermes.current_agent(), "kagent/hermes")
        self.assertFalse(hermes.resume_conversation(self.app, self.chat_data, "nope")[0])

    async def test_buttons_resume_and_remove(self):
        hermes.note_conversation(self._task("ctx-coder-00002", "fix /logs"), "kagent/coder", 6000)
        q = SimpleNamespace(data="hm:v:rctx-coder-00", answer=AsyncMock(), edit_message_text=AsyncMock(),
                            message=SimpleNamespace(chat_id=7, reply_text=AsyncMock()))
        update = SimpleNamespace(callback_query=q, effective_user=SimpleNamespace(id=42),
                                 effective_chat=SimpleNamespace(id=7))
        context = SimpleNamespace(application=self.app, chat_data=self.chat_data, bot=AsyncMock())
        import ai_mode
        with (patch.object(ai_mode, "enter", AsyncMock()) as enter,
              patch.object(ai_mode, "refresh_all", AsyncMock())):
            await hermes.on_button(update, context)
        enter.assert_awaited_once()
        self.assertEqual(self.chat_data["hermes_ctx"], "ctx-coder-00002")
        q.edit_message_text.assert_awaited_once()
        q.data = "hm:v:dctx-coder-00"
        await hermes.on_button(update, context)
        self.assertEqual(hermes._convos_load(), [])
        q.answer.assert_awaited_with("Removed from the list")


class HermesHandoverTests(unittest.IsolatedAsyncioTestCase):
    """Near the end of the window Hermes writes a note, the bot starts a fresh conversation, and the
    note rides in front of the owner's next message there."""

    TABLE = [("kagent/hermes", "qwen3:8b", 32768)]

    def setUp(self):
        self.chat_data = {"hermes_ctx": "old-ctx", "hermes_used": 1}
        self.enterContext(patch.object(hermes, "_agent_table", return_value=self.TABLE))
        self.enterContext(patch.object(hermes, "_agent_now", return_value="kagent/hermes"))
        self.say = self.enterContext(patch.object(hermes, "_say", AsyncMock()))

    @staticmethod
    def _task(text="", total=0, state="completed"):
        meta = {"kagent.dev/a2a/usage": {"totalTokenCount": total}} if total else {}
        return {"id": "t1", "contextId": "old-ctx", "status": {"state": state},
                "artifacts": [{"metadata": meta, "parts": [{"text": text}] if text else []}]}

    async def test_below_threshold_nothing_happens(self):
        with patch.object(hermes, "_turn") as turn:
            await hermes._handover(None, 42, self.chat_data, self._task(), 20000, False)
        turn.assert_not_called()
        self.assertEqual(self.chat_data["hermes_ctx"], "old-ctx")

    async def test_note_written_and_carried_into_fresh_conversation(self):
        note = "The owner asked why sonarr is stuck. Found gluetun down; restarted it. Open: check qbit."
        with patch.object(hermes, "_turn", return_value=self._task(note, 28500)) as turn:
            await hermes._handover(None, 42, self.chat_data, self._task(), 28000, False)
        sent = turn.call_args.args[0]
        self.assertEqual(sent["contextId"], "old-ctx")             # asked in the old conversation
        self.assertIn("handover note", sent["parts"][0]["text"])
        self.assertNotIn("hermes_ctx", self.chat_data)               # next message starts fresh
        self.assertIn("85% full", self.say.await_args.args[2])

        msg = hermes._with_handover(hermes._message("and now?", None), self.chat_data)
        text = msg["parts"][0]["text"]
        self.assertIn(note, text)
        self.assertTrue(text.endswith("The owner's new message:\nand now?"))
        self.assertNotIn("hermes_handover", self.chat_data)          # used once
        again = hermes._with_handover(hermes._message("next", None), self.chat_data)
        self.assertEqual(again["parts"][0]["text"], "next")
        task = {"contextId": "new", "history": [{"role": "user", "parts": [{"text": text}]}]}
        self.assertEqual(hermes._first_user_text(task), "and now?")

    async def test_full_conversation_starts_fresh_without_asking(self):
        with patch.object(hermes, "_turn") as turn:
            await hermes._handover(None, 42, self.chat_data, self._task(), 32768, True)
        turn.assert_not_called()                                    # no room left to write a note
        self.assertNotIn("hermes_ctx", self.chat_data)
        self.assertEqual(self.chat_data["hermes_handover"], hermes.HANDOVER_FALLBACK)

    async def test_failed_note_still_starts_fresh(self):
        with patch.object(hermes, "_turn", side_effect=hermes.HermesUnavailable("down")):
            await hermes._handover(None, 42, self.chat_data, self._task(), 30000, False)
        self.assertNotIn("hermes_ctx", self.chat_data)
        self.assertEqual(self.chat_data["hermes_handover"], hermes.HANDOVER_FALLBACK)

    def test_handover_not_added_to_running_conversation_or_approvals(self):
        self.chat_data["hermes_handover"] = "note"
        for msg in (hermes._message("hi", "ctx"), hermes._message(None, None, "task", {"approvals": []})):
            self.assertEqual(hermes._with_handover(msg, self.chat_data), msg)
        self.assertEqual(self.chat_data["hermes_handover"], "note")


class HermesClusterStatusTests(unittest.TestCase):
    """/hermes status shows minikube, agents, pods and Argo CD from hermes-status on the PC."""

    GOOD = {"cluster": {"ok": True}, "nodes": [{"name": "minikube", "ready": True}],
            "agents": [{"name": "hermes", "ready": True, "reason": ""}, {"name": "coder", "ready": True}],
            "pods": {"kagent": {"ready": 6, "total": 6, "bad": []}, "argocd": {"ready": 7, "total": 7, "bad": []}},
            "argocd": {"app": "hermes", "sync": "Synced", "health": "Healthy", "revision": "abc1234",
                       "phase": "Succeeded", "message": ""}}
    AGS = [("kagent/hermes", "qwen3:8b")]

    def test_all_good(self):
        text, _ = hermes._status_view(self.AGS, [True], [], self.GOOD, "abc1234")
        self.assertTrue(text.startswith("✅ Hermes is up"), text)
        self.assertIn("☸️ minikube: ✅ up", text)
        self.assertIn("hermes ✅ Ready", text)
        self.assertIn("kagent 6/6 · argocd 7/7", text)
        self.assertIn("✅ Synced · Healthy · abc1234", text)
        self.assertNotIn("the Pi is on", text)

    def test_problems_are_listed(self):
        st = json.loads(json.dumps(self.GOOD))
        st["agents"][0] = {"name": "hermes", "ready": False, "reason": "SnapshotBuilding"}
        st["pods"]["kagent"] = {"ready": 5, "total": 6, "bad": ["hermes-0: CrashLoopBackOff (restarts 4)"]}
        st["argocd"].update(sync="OutOfSync", health="Degraded", phase="Failed", message="apply failed")
        text, _ = hermes._status_view(self.AGS, [True], [], st, "def5678")
        self.assertTrue(text.startswith("⚠️ Hermes is not fully up"), text)
        self.assertIn("hermes ⏳ SnapshotBuilding", text)
        self.assertIn("kagent 5/6 ⚠️", text)
        self.assertIn("⚠️ kagent/hermes-0: CrashLoopBackOff", text)
        self.assertIn("OutOfSync · Degraded · abc1234 (the Pi is on def5678)", text)
        self.assertIn("last sync: Failed: apply failed", text)

    def test_minikube_down_and_no_answer(self):
        text, _ = hermes._status_view(self.AGS, [False], None, {"cluster": {"ok": False, "error": "connection refused"}})
        self.assertIn("minikube: ❌ not answering (connection refused)", text)
        text, _ = hermes._status_view(self.AGS, [False], None, None)
        self.assertIn("no answer from hermes-status", text)
        text, _ = hermes._status_view(self.AGS, [True], None)          # not asked: old layout
        self.assertTrue(text.startswith("🤖 Agents at"), text)

    def test_backup_check_line(self):
        text, _ = hermes._status_view(self.AGS, [True], [], backup="🧯 Backup Hermes (NpuLaptop): not checked yet")
        self.assertIn("🧯 Backup Hermes (NpuLaptop): not checked yet", text)
        text, _ = hermes._status_view(self.AGS, [True], [])
        self.assertNotIn("Backup Hermes", text)

    def test_status_url_follows_hermes_url(self):
        self.assertEqual(re.sub(r"(//[^/:]+)(:\d+)?$", r"\1:8084", "http://192.168.1.2:8083"),
                         "http://192.168.1.2:8084")
