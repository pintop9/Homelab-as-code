"""/help and /menu stay in step: one short message, every menu command listed, same sections."""
import json
import os
import subprocess
import sys
import unittest

import menu

BOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# Starting the whole bot in the simulator takes well under a minute on an idle Pi. On 2026-12-23 it
# took over 300 s at a load of 17 and failed this file for a PR that hadn't touched it. The tests now
# run first in line (pitests.slice), and the limit is doubled for the day they don't.
SIM_TIMEOUT = int(os.environ.get("TGSIM_TEST_TIMEOUT") or 600)


def _sim(*steps):
    try:
        p = subprocess.run([sys.executable, os.path.join(BOT_DIR, "tgsim.py"), "--json", "--real", *steps],
                           capture_output=True, text=True, timeout=SIM_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise AssertionError(f"the bot didn't start in the simulator within {SIM_TIMEOUT} s: the machine "
                             "is overloaded (check its load), or the bot hangs at start") from None
    return p.returncode, json.loads(p.stdout)


class HelpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.code, cls.result = _sim("/help")
        cls.sent = [e for e in cls.result["events"] if e["kind"] == "send"]

    def test_help_is_one_message_telegram_accepts(self):
        self.assertEqual((self.code, self.result["problems"]), (0, []))
        self.assertEqual(len(self.sent), 1, "help should fit in one message")

    def test_every_menu_command_is_in_help(self):
        text = self.sent[0]["text"]
        cmds = {it[2] for _, _, items in menu.SECTIONS for it in items if it[2]}
        missing = sorted(c for c in cmds if f"/{c}" not in text)
        self.assertEqual(missing, [], "add these to HELP_TEXT in gsbot2.py")

    def test_help_has_the_menu_sections(self):
        text = self.sent[0]["text"]
        for _, name, _ in menu.SECTIONS:
            self.assertIn(name, text)


if __name__ == "__main__":
    unittest.main()


class HomeRecentTests(unittest.TestCase):
    """Issue 280: Downloads showed twice on the home screen (⭐ recent + the fixed button)."""

    def _labels(self, user_data):
        kb = menu.home_keyboard(user_data)
        return [b.callback_data for row in kb.inline_keyboard for b in row]

    def test_quick_buttons_are_never_repeated_as_recent(self):
        data = self._labels({"mn_recent": ["dls", "dl", "vpn", "sts", "upl"]})
        self.assertEqual(len(data), len(set(data)), data)
        self.assertIn("mn:r:upl", data)

    def test_quick_items_are_not_remembered(self):
        class Ctx:
            user_data = {"mn_recent": ["upl"]}
        menu._remember(Ctx, "dls")
        self.assertEqual(Ctx.user_data["mn_recent"], ["upl"])
        menu._remember(Ctx, "cln")
        self.assertEqual(Ctx.user_data["mn_recent"], ["cln", "upl"])
