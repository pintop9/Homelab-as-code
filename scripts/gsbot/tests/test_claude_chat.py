import asyncio
import os
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import claude_chat


def _exe(path: Path) -> str:
    path.write_text("#!/bin/sh\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


class FindCliTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        for p in (patch.object(claude_chat, "_SDK_ERROR", ""),
                  patch.dict(os.environ, {"HOME": str(self.tmp)})):
            p.start()
            self.addCleanup(p.stop)

    def test_explicit_path(self):
        cli = _exe(self.tmp / "claude")
        with patch.object(claude_chat, "CLI_SETTING", cli):
            self.assertEqual(claude_chat.find_cli(), cli)
            self.assertIsNone(claude_chat.cli_problem())

    def test_explicit_path_missing(self):
        with patch.object(claude_chat, "CLI_SETTING", str(self.tmp / "nope")):
            self.assertIsNone(claude_chat.find_cli())
            self.assertIn("CLAUDE_CLI_PATH", claude_chat.cli_problem())

    def test_finds_local_bin_when_not_on_path(self):
        (self.tmp / ".local/bin").mkdir(parents=True)
        cli = _exe(self.tmp / ".local/bin/claude")
        with patch.object(claude_chat, "CLI_SETTING", ""), \
                patch.object(claude_chat.shutil, "which", return_value=None):
            self.assertEqual(claude_chat.find_cli(), cli)

    def test_not_installed(self):
        with patch.object(claude_chat, "CLI_SETTING", ""), \
                patch.object(claude_chat.shutil, "which", return_value=None), \
                patch.object(claude_chat.os.path, "isfile", return_value=False):
            self.assertIsNone(claude_chat.find_cli())
            self.assertIn("install.sh", claude_chat.cli_problem())

    def test_bundled(self):
        with patch.object(claude_chat, "CLI_SETTING", "bundled"):
            self.assertIsNone(claude_chat.find_cli())
            self.assertIsNone(claude_chat.cli_problem())

    def test_sdk_missing(self):
        with patch.object(claude_chat, "_SDK_ERROR", "No module"):
            self.assertIn("pip install claude-agent-sdk", claude_chat.cli_problem())


class AuthEnvTests(unittest.TestCase):
    def test_login_hides_api_key(self):
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-ant-x"}), \
                patch.object(claude_chat, "AUTH", "login"):
            self.assertEqual(claude_chat._auth_env(), {"ANTHROPIC_API_KEY": ""})

    def test_key_mode_keeps_api_key(self):
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-ant-x"}), \
                patch.object(claude_chat, "AUTH", "key"):
            self.assertEqual(claude_chat._auth_env(), {})

    def test_error_hint_login(self):
        self.assertIn("/login", claude_chat._error_hint("Not logged in · Please run /login"))
        self.assertIn("/login", claude_chat._error_hint("Authentication error · Claude Code isn't signed in"))
        self.assertEqual(claude_chat._error_hint("something else"), "")
        self.assertEqual(claude_chat._error_hint("nginx returned 401 for the authentication page"), "")


class StartTaskTests(unittest.IsolatedAsyncioTestCase):
    async def test_refuses_without_cli(self):
        bot = SimpleNamespace(send_message=AsyncMock())
        with patch.object(claude_chat, "cli_problem", return_value="Claude Code isn't installed"), \
                patch.multiple(claude_chat, OWNER_ID=42, _running={}):
            err = await claude_chat.start_task(SimpleNamespace(), bot, 1, "hi")
        self.assertIn("isn't installed", err)
        bot.send_message.assert_not_called()

    async def test_refuses_other_chats(self):
        """A group or anyone else's chat never starts Claude, even from another module."""
        bot = SimpleNamespace(send_message=AsyncMock())
        with patch.object(claude_chat, "cli_problem", return_value=None), \
                patch.multiple(claude_chat, OWNER_ID=42, _running={}):
            err = await claude_chat.start_task(SimpleNamespace(), bot, -100123, "hi")
        self.assertIn("private chat", err)
        bot.send_message.assert_not_called()


class OwnerTests(unittest.TestCase):
    def _upd(self, user_id, chat_id):
        return SimpleNamespace(effective_user=SimpleNamespace(id=user_id),
                               effective_chat=SimpleNamespace(id=chat_id))

    def test_owner_private_chat_only(self):
        with patch.object(claude_chat, "OWNER_ID", 42):
            self.assertTrue(claude_chat._is_owner(self._upd(42, 42)))
            self.assertFalse(claude_chat._is_owner(self._upd(42, -100123)))   # owner in a group
            self.assertFalse(claude_chat._is_owner(self._upd(7, 42)))
            self.assertFalse(claude_chat._is_owner(self._upd(7, 7)))
        with patch.object(claude_chat, "OWNER_ID", 0):
            self.assertFalse(claude_chat._is_owner(self._upd(0, 0)))


class PermModeTests(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(claude_chat._perm_mode(""), "auto")
        self.assertEqual(claude_chat._perm_mode(" AUTO "), "auto")
        self.assertEqual(claude_chat._perm_mode("ask"), "ask")
        self.assertEqual(claude_chat._perm_mode("acceptedits"), "acceptEdits")
        self.assertEqual(claude_chat._perm_mode("yolo"), "ask")   # unknown = safest

    def test_default_is_auto(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CLAUDE_PERMISSION_MODE", None)
            self.assertEqual(claude_chat._perm_mode(claude_chat._env("CLAUDE_PERMISSION_MODE", "")), "auto")


class NoteModeTests(unittest.IsolatedAsyncioTestCase):
    async def test_warns_once_when_auto_unavailable(self):
        bot = SimpleNamespace(send_message=AsyncMock())
        st = claude_chat._new_state("hi")
        with patch.multiple(claude_chat, PERM_MODE="auto", _warned_no_auto=False):
            await claude_chat._note_mode(bot, 42, st, {"permissionMode": "default"})
            await claude_chat._note_mode(bot, 42, st, {"permissionMode": "default"})
        self.assertEqual(st["mode"], "default")
        self.assertEqual(bot.send_message.await_count, 1)
        self.assertIn("Auto mode isn't available", bot.send_message.await_args.args[1])

    async def test_quiet_when_auto_runs(self):
        bot = SimpleNamespace(send_message=AsyncMock())
        st = claude_chat._new_state("hi")
        with patch.multiple(claude_chat, PERM_MODE="auto", _warned_no_auto=False):
            await claude_chat._note_mode(bot, 42, st, {"permissionMode": "auto"})
            await claude_chat._note_mode(bot, 42, st, {})
        self.assertEqual(st["mode"], "auto")
        bot.send_message.assert_not_called()


@unittest.skipIf(claude_chat.sdk is None, "claude-agent-sdk not installed")
class OldSdkTests(unittest.TestCase):
    def test_old_sdk_without_cli_path_fails_loudly(self):
        def old_options(**kw):
            if "cli_path" in kw:
                raise TypeError("unexpected keyword argument 'cli_path'")
            return kw
        with patch.object(claude_chat, "find_cli", return_value="/usr/local/bin/claude"), \
                patch.object(claude_chat, "ClaudeAgentOptions", side_effect=old_options):
            with self.assertRaisesRegex(RuntimeError, "pip install -U claude-agent-sdk"):
                claude_chat._options(None)

    def test_old_sdk_never_drops_btw_safety_fields(self):
        seen = []

        def old_options(**kw):
            seen.append(dict(kw))
            if "setting_sources" in kw or "fork_session" in kw:
                raise TypeError("unexpected keyword argument")
            return kw
        with patch.object(claude_chat, "find_cli", return_value=None), \
                patch.object(claude_chat, "ClaudeAgentOptions", side_effect=old_options):
            with self.assertRaises(RuntimeError):
                claude_chat._options("sid", tools=[], fork_session=True)
        self.assertTrue(all(k.get("tools") == [] and k.get("fork_session") for k in seen))


@unittest.skipIf(claude_chat.sdk is None, "claude-agent-sdk not installed")
class OptionsTests(unittest.TestCase):
    def test_options_use_local_cli_and_hide_key(self):
        with patch.object(claude_chat, "find_cli", return_value="/usr/local/bin/claude"), \
                patch.object(claude_chat, "AUTH", "login"), \
                patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-ant-x"}):
            opts = claude_chat._options(None)
        self.assertEqual(str(opts.cli_path), "/usr/local/bin/claude")
        self.assertEqual(opts.env.get("ANTHROPIC_API_KEY"), "")

    def test_auto_mode_passed_to_claude_code(self):
        with patch.object(claude_chat, "find_cli", return_value=None), \
                patch.object(claude_chat, "PERM_MODE", "auto"):
            self.assertEqual(claude_chat._options(None).permission_mode, "auto")

    def test_ask_mode_leaves_default(self):
        with patch.object(claude_chat, "find_cli", return_value=None), \
                patch.object(claude_chat, "PERM_MODE", "ask"):
            self.assertIsNone(claude_chat._options(None).permission_mode)

    def test_auto_keeps_approval_fallback(self):
        """In auto mode the ✅/❌ callback stays, for when the check keeps blocking
        or auto mode isn't available."""
        seen = {}

        class FakeClient:
            def __init__(self, options):
                seen.update(options)

            async def __aenter__(self):
                raise RuntimeError("stop here")

            async def __aexit__(self, *a):
                return False
        bot = SimpleNamespace(send_message=AsyncMock(), edit_message_text=AsyncMock())
        st = claude_chat._new_state("hi")
        with patch.object(claude_chat, "PERM_MODE", "auto"), \
                patch.object(claude_chat, "_options", side_effect=lambda r, **kw: kw), \
                patch.object(claude_chat, "ClaudeSDKClient", FakeClient), \
                patch.multiple(claude_chat, _running={42: st}, _last={}):
            asyncio.run(claude_chat._run(bot, 42, st))
        self.assertIn("can_use_tool", seen)
        self.assertEqual(seen["allowed_tools"], claude_chat.READ_ONLY_TOOLS)


if __name__ == "__main__":
    unittest.main()
