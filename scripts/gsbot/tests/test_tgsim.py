"""tgsim: the whole bot chats against a fake Telegram, and Telegram's rules are applied."""
import json
import os
import subprocess
import sys
import unittest

import tgsim

BOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# the same limit and reason as tests/test_help_menu.py
SIM_TIMEOUT = int(os.environ.get("TGSIM_TEST_TIMEOUT") or 600)


def sim(*args):
    """Run tgsim in its own process (it imports the bot from a temp copy). → (exit code, result)."""
    try:
        p = subprocess.run([sys.executable, os.path.join(BOT_DIR, "tgsim.py"), "--json", *args],
                           capture_output=True, text=True, timeout=SIM_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise AssertionError(f"tgsim didn't finish within {SIM_TIMEOUT} s: the machine is overloaded "
                             "(check its load), or the bot hangs at start") from None
    try:
        return p.returncode, json.loads(p.stdout)
    except ValueError:
        raise AssertionError(f"tgsim printed no JSON (exit {p.returncode}):\n{p.stdout[-2000:]}\n{p.stderr[-2000:]}")


class RulesTests(unittest.TestCase):
    def test_html_is_rendered(self):
        self.assertEqual(tgsim.render_html("<b>a</b> &lt;x&gt; <a href='u'>l</a>"), "a <x> l")

    def test_bad_html_is_rejected(self):
        for bad in ("<b>open", "a < b", "<div>x</div>", "<b><i>x</b></i>", "x</b>"):
            with self.assertRaises(tgsim.Reject, msg=bad):
                tgsim.render_html(bad)

    def test_callback_data_limit(self):
        ok = {"inline_keyboard": [[{"text": "a", "callback_data": "x" * 64}]]}
        tgsim.check_markup(ok)
        for bad in ({"text": "a", "callback_data": "x" * 65}, {"text": "a", "callback_data": ""},
                    {"text": " ", "callback_data": "x"}, {"text": "a"}):
            with self.assertRaises(tgsim.Reject, msg=str(bad)):
                tgsim.check_markup({"inline_keyboard": [[bad]]})

    def test_long_and_empty_text_rejected(self):
        t = tgsim.FakeTelegram()
        t.api_sendMessage({"chat_id": 1, "text": "x" * 4096}, {})
        for bad in ("x" * 4097, "", "<b> </b>"):
            with self.assertRaises(tgsim.Reject):
                t.api_sendMessage({"chat_id": 1, "text": bad, "parse_mode": "HTML"}, {})

    def test_unchanged_edit_rejected(self):
        t = tgsim.FakeTelegram()
        m = t.api_sendMessage({"chat_id": 1, "text": "hi"}, {})
        with self.assertRaises(tgsim.Reject):
            t.api_editMessageText({"chat_id": 1, "message_id": m["message_id"], "text": "hi"}, {})
        t.api_editMessageText({"chat_id": 1, "message_id": m["message_id"], "text": "ho"}, {})


class ChatTests(unittest.TestCase):
    def test_demo_conversation(self):
        code, r = sim("/start", "tap:Downloads", "expect:qBittorrent", "expect-not:Traceback",
                      "tap:Demo home", "expect:Demo mode")
        self.assertEqual((code, r["problems"]), (0, []))

    def test_failed_expectation_and_missing_button_fail_the_run(self):
        code, r = sim("/start", "expect:this text is nowhere", "tap:no such button")
        self.assertEqual(code, 1)
        self.assertEqual(len(r["problems"]), 2)

    def test_strangers_get_no_answer(self):
        code, r = sim("as:555", "/status", "expect-not:SNAPSHOT")
        self.assertEqual((code, r["problems"]), (0, []))
        after = r["events"][[e["kind"] for e in r["events"]].index("user", 1):]
        self.assertFalse([e for e in after if e["kind"] in ("send", "edit")], "the bot answered a stranger")

    def test_every_demo_button_works(self):
        """Press every button the demo shows: no crash, nothing Telegram would refuse."""
        code, r = sim("--crawl", "400")
        self.assertEqual((code, r["problems"]), (0, []))
        pressed = sum(1 for e in r["events"] if e["kind"] == "user" and e.get("data"))
        self.assertGreater(pressed, 50)

    def test_help_fits_telegram(self):
        """/help outgrew one message (4096 characters) once; it must arrive whole."""
        code, r = sim("--real", "/help", "expect:/menu")
        self.assertEqual((code, r["problems"]), (0, []))
        text = "\n".join(e["text"] for e in r["events"] if e["kind"] == "send")
        for cmd in ("/status", "/dl", "/vpn", "/speedtest"):
            self.assertIn(cmd, text)


if __name__ == "__main__":
    unittest.main()
