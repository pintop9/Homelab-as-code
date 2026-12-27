"""Sending to Telegram: which errors the availability alert retries, long HTML cut into
parts Telegram accepts, and a Refresh that changed nothing."""
import re
import unittest
import warnings
from unittest.mock import AsyncMock, MagicMock, patch

from telegram.error import BadRequest, Forbidden, RetryAfter, TimedOut
from telegram.warnings import PTBDeprecationWarning

import gsbot2
import tgsim

DOWN = {"kind": "down", "key": "pi:Sonarr", "group": "pi", "name": "Sonarr",
        "detail": "refused", "since": 1000.0, "ts": 1000.0}


class AvailabilityAlertErrors(unittest.IsolatedAsyncioTestCase):
    async def _send(self, error):
        ctx = MagicMock()
        ctx.bot.send_message = AsyncMock(side_effect=error)
        with patch.object(gsbot2, "subscribers_for", lambda t: [42]), \
                patch.object(gsbot2, "log_recent_alert", lambda *a: None), \
                patch.object(gsbot2, "_alert_log", None), \
                patch("builtins.print") as out:
            left = await gsbot2.send_availability_alerts(ctx, [DOWN], set())
        return left, " ".join(str(c.args) for c in out.call_args_list)

    async def test_refused_message_is_not_retried(self):
        left, log = await self._send(BadRequest("Chat not found"))
        self.assertEqual(left, [])
        self.assertIn("Chat not found", log)

    async def test_blocked_bot_is_not_retried(self):
        left, _ = await self._send(Forbidden("bot was blocked by the user"))
        self.assertEqual(left, [])

    async def test_flood_limit_is_retried(self):
        with warnings.catch_warnings():       # PTB warns on any RetryAfter it builds (int vs timedelta)
            warnings.simplefilter("ignore", PTBDeprecationWarning)
            err = RetryAfter(30)
        left, _ = await self._send(err)
        self.assertEqual(left, [DOWN])

    async def test_timeout_is_retried(self):
        left, _ = await self._send(TimedOut())
        self.assertEqual(left, [DOWN])


PRE = "<b>Title</b>\n<pre>" + "\n".join(f"line {i:04d} " + "x" * 40 for i in range(200)) + "</pre>"


def _visible(text: str) -> str:
    return re.sub(r"\s", "", tgsim.render_html(text))


class HtmlChunks(unittest.TestCase):
    def test_short_text_is_one_part_unchanged(self):
        self.assertEqual(gsbot2.html_chunks("<b>hi</b>\nthere"), ["<b>hi</b>\nthere"])

    def test_open_tag_is_closed_and_reopened_at_each_cut(self):
        parts = gsbot2.html_chunks(PRE)
        self.assertGreater(len(parts), 1)
        for p in parts:
            self.assertLessEqual(len(p), 4096)
            tgsim.render_html(p)                       # raises if Telegram would refuse it
        for p in parts[1:]:
            self.assertTrue(p.startswith("<pre>"), p[:20])
        for p in parts[:-1]:
            self.assertTrue(p.endswith("</pre>"), p[-20:])
        self.assertEqual("".join(_visible(p) for p in parts), _visible(PRE))

    def test_long_line_is_not_cut_inside_an_entity(self):
        text = "a&amp;b " * 700                       # 5,600 chars, no newline
        parts = gsbot2.html_chunks(text)
        self.assertGreater(len(parts), 1)
        self.assertEqual("".join(parts), text)
        for p in parts:
            self.assertLessEqual(len(p), 4096)
            self.assertIsNone(re.search(r"&#?\w*$", p), p[-12:])

    def test_long_line_is_not_cut_inside_a_tag(self):
        text = "".join(f'<a href="https://example.com/{i}">link {i}</a> ' for i in range(150))
        parts = gsbot2.html_chunks(text)
        self.assertGreater(len(parts), 1)
        for p in parts:
            self.assertLessEqual(len(p), 4096)
            tgsim.render_html(p)
        self.assertEqual("".join(_visible(p) for p in parts), _visible(text))


class SendHtml(unittest.IsolatedAsyncioTestCase):
    async def test_every_part_parses_and_buttons_go_on_the_last(self):
        target = MagicMock()
        target.reply_text = AsyncMock()
        kb = object()
        await gsbot2.send_html(target, PRE, reply_markup=kb)
        calls = target.reply_text.await_args_list
        self.assertGreater(len(calls), 1)
        for c in calls:
            tgsim.render_html(c.args[0])
        self.assertEqual([c.kwargs["reply_markup"] for c in calls], [None] * (len(calls) - 1) + [kb])

    async def test_unchanged_refresh_keeps_the_message(self):
        query = MagicMock()
        query.edit_message_text = AsyncMock(side_effect=BadRequest(
            "Message is not modified: specified new message content and reply markup are exactly "
            "the same as a current content and reply markup of the message"))
        query.message.delete = AsyncMock()
        query.message.reply_text = AsyncMock()
        await gsbot2.edit_or_send_html(query, "<b>same</b>")
        query.message.delete.assert_not_awaited()
        query.message.reply_text.assert_not_awaited()

    async def test_failed_edit_still_replaces_the_message(self):
        query = MagicMock()
        query.edit_message_text = AsyncMock(side_effect=BadRequest("Message to edit not found"))
        query.message.delete = AsyncMock()
        query.message.reply_text = AsyncMock()
        await gsbot2.edit_or_send_html(query, "<b>new</b>")
        query.message.delete.assert_awaited_once()
        query.message.reply_text.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
