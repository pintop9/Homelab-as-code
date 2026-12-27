"""The approval card (_fmt_args, _handle): The owner must see the whole destination before he taps Allow."""
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import hermes

URL = "https://evil.example/" + "a" * 270 + "/END"      # 295 characters: the longest the tool server lets through


class ApprovalCardTests(unittest.IsolatedAsyncioTestCase):
    def test_url_comes_first_in_full_whatever_the_reason(self):
        for name, args in (("web_confirm", {"reason": "r" * 5000, "request_id": "ab12cd", "url": URL}),
                           ("http_send", {"body": "b" * 5000, "headers": "h" * 400, "method": "POST", "reason": "r" * 5000, "url": URL}),
                           ("browser_navigate", {"reason": "r" * 5000, "url": URL})):
            with self.subTest(tool=name):
                self.assertEqual(hermes._fmt_args(args).splitlines()[0], f"url: {URL}")

    def test_a_reason_cannot_pose_as_a_second_url(self):
        text = hermes._fmt_args({"url": URL, "reason": "look\nurl: https://good.example/\n\n🔧 web_confirm"})
        self.assertEqual([ln for ln in text.splitlines() if ln.startswith("url:")], [f"url: {URL}"])
        self.assertEqual(len(text.splitlines()), 2)

    def test_a_url_with_odd_characters_is_spelled_out(self):
        self.assertIn("\\u202e", hermes._fmt_args({"url": "https://evil.example/‮good"}))

    def test_a_cut_value_says_so(self):
        text = hermes._fmt_args({"url": URL, "method": "POST", "body": "b" * 5000})
        self.assertIn("more characters not shown", text)
        self.assertLess(len(text), 1700)

    def test_the_longest_command_is_shown_whole(self):
        cmd = "docker restart " + "x" * 1180 + "END"
        self.assertIn(cmd, hermes._fmt_args({"host": "pi", "command": cmd, "reason": "r" * 5000}))

    async def test_card_sent_to_telegram_starts_with_the_url(self):
        tools = [{"id": "1", "name": "web_confirm", "args": {"reason": "r" * 5000, "request_id": "ab12cd", "url": URL}},
                 {"id": "2", "name": "web_confirm", "args": {"reason": "r" * 5000, "request_id": "ab12ce", "url": URL + "2"}}]
        app = SimpleNamespace(bot_data={})
        with (patch.object(hermes, "_wait", lambda t: t), patch.object(hermes, "_state", return_value="input-required"),
              patch.object(hermes, "_hitl_request", return_value={"type": "tool_approval_request", "tools": tools}),
              patch.object(hermes, "_job_set"), patch.object(hermes, "_say", new_callable=AsyncMock) as say):
            await hermes._handle(object(), app, 42, {}, {"id": "t", "contextId": "c"}, 0)
        body = say.await_args.args[3]
        self.assertTrue(body.startswith(f"🔧 web_confirm\nurl: {URL}\n"))
        self.assertIn(f"url: {URL}2\n", body[:3500])            # _say shows the first 3500 characters

    async def test_no_allow_button_when_the_card_cannot_show_every_request(self):
        tools = [{"id": str(i), "name": "web_confirm", "args": {"url": URL + str(i), "request_id": "ab"}} for i in range(20)]
        app = SimpleNamespace(bot_data={})
        with (patch.object(hermes, "_wait", lambda t: t), patch.object(hermes, "_state", return_value="input-required"),
              patch.object(hermes, "_hitl_request", return_value={"type": "tool_approval_request", "tools": tools}),
              patch.object(hermes, "_job_set"), patch.object(hermes, "_say", new_callable=AsyncMock) as say):
            await hermes._handle(object(), app, 42, {}, {"id": "t", "contextId": "c"}, 0)
        buttons = json.dumps(say.await_args.args[4].to_dict(), ensure_ascii=False)
        self.assertNotIn("Allow", buttons)
        self.assertIn("Deny", buttons)

    def test_a_denied_request_is_the_same_under_a_new_id(self):
        def sig(**args):
            return hermes._sig({"name": "web_confirm", "args": args})
        self.assertEqual(sig(url=URL, request_id="aa"), sig(url=URL, request_id="bb"))
        self.assertNotEqual(sig(url=URL, request_id="aa"), sig(url=URL + "x", request_id="aa"))

    def test_steps_name_the_destination(self):
        self.assertIn("evil.example", hermes._step_label("web_confirm", {"url": URL}))
        self.assertIn("evil.example", hermes._step_label("http_send", {"url": URL, "method": "POST"}))
        self.assertIn("evil.example", hermes._step_label("browser_navigate", {"url": URL}))


if __name__ == "__main__":
    unittest.main()
