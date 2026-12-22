import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import codex_chat


class CodexChatTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.sessions = Path(temp) / "sessions.json"
        self.enterContext(patch.multiple(
            codex_chat, OWNER_ID=42, SESSIONS_FILE=self.sessions, _running={}, _last={}
        ))
        self.enterContext(patch.object(codex_chat.ai_usage, "codex_bin", return_value="codex"))
        self.record = self.enterContext(patch.object(codex_chat.ai_usage, "record"))
        self.spawn = self.enterContext(patch.object(asyncio, "create_subprocess_exec"))
        self.bot = SimpleNamespace(send_message=AsyncMock(
            return_value=SimpleNamespace(edit_text=AsyncMock())
        ))
        self.app = SimpleNamespace(create_task=asyncio.create_task)
        self.chat_id = 123

    def process(self, *lines, exit_code=0):
        proc = Mock(returncode=None)
        proc.stdout = MagicMock()
        proc.stdout.__aiter__.return_value = lines
        proc.stderr.read = AsyncMock(return_value=b"")
        proc.wait = AsyncMock(return_value=exit_code)
        return proc

    async def start(self):
        self.assertIsNone(await codex_chat.start_task(self.app, self.bot, self.chat_id, "hello"))
        return codex_chat._running[self.chat_id]["task"]

    async def test_stop_during_spawn_terminates_process(self):
        spawning = asyncio.Event()
        release = asyncio.Event()
        proc = self.process()

        def terminate():
            proc.returncode = -15

        proc.terminate.side_effect = terminate

        async def spawn(*args, **kwargs):
            spawning.set()
            await release.wait()
            return proc

        self.spawn.side_effect = spawn
        task = await self.start()
        try:
            await asyncio.wait_for(spawning.wait(), 2)
            self.assertTrue(await codex_chat._stop(self.chat_id))
            self.assertFalse(task.done())
            self.assertIsNotNone(
                await codex_chat.start_task(self.app, self.bot, self.chat_id, "duplicate")
            )
        finally:
            release.set()
            await asyncio.wait_for(task, 2)

        proc.terminate.assert_called_once_with()
        proc.wait.assert_awaited_once()
        proc.stdout.__aiter__.assert_not_called()
        self.assertNotIn(self.chat_id, codex_chat._running)
        self.assertIsNone(codex_chat._last[self.chat_id]["proc"])
        self.assertIn("Stopped", self.bot.send_message.return_value.edit_text.await_args.args[0])

    async def test_completed_run_saves_thread_and_reports_reply_and_usage(self):
        self.spawn.return_value = self.process(
            b"startup banner",
            b"{malformed",
            b'{"type":"thread.started","thread_id":"thread-1"}',
            b'{"type":"item.completed","item":{"type":"agent_message","text":"Hello back"}}',
            b'{"type":"turn.completed","usage":{"input_tokens":12,"output_tokens":4,"cached_input_tokens":3}}',
        )

        await asyncio.wait_for(await self.start(), 2)

        self.assertEqual(codex_chat._sessions(), {str(self.chat_id): "thread-1"})
        self.bot.send_message.assert_any_await(
            self.chat_id, f"{codex_chat.TAG}\nHello back", disable_web_page_preview=True
        )
        self.record.assert_called_once_with("codex", input_tokens=12, output_tokens=4, cached_tokens=3)
        self.assertIn("Done", self.bot.send_message.return_value.edit_text.await_args.args[0])
        self.assertNotIn(self.chat_id, codex_chat._running)

    async def test_missing_resumed_thread_is_cleared_for_next_run(self):
        codex_chat._set_session(self.chat_id, "expired")
        codex_chat._set_session(456, "keep")
        self.spawn.return_value = self.process(
            b'{"type":"turn.failed","error":{"message":"no rollout found"}}', exit_code=1
        )

        await asyncio.wait_for(await self.start(), 2)

        self.assertEqual(self.spawn.await_args.args[:4], ("codex", "exec", "resume", "expired"))
        self.assertEqual(codex_chat._sessions(), {"456": "keep"})
        self.assertIn("next message starts a new one", codex_chat._last[self.chat_id]["error"])
        self.assertIn("Failed", self.bot.send_message.return_value.edit_text.await_args.args[0])

    async def test_non_owner_cannot_start_codex_from_command(self):
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=99),
            effective_chat=SimpleNamespace(id=self.chat_id),
            message=SimpleNamespace(reply_text=AsyncMock()),
        )
        context = SimpleNamespace(args=["hello"], application=self.app, bot=self.bot)

        await codex_chat.codex_cmd(update, context)

        self.assertIn("owner-only", update.message.reply_text.await_args.args[0])
        self.assertNotIn(self.chat_id, codex_chat._running)
        self.spawn.assert_not_awaited()
