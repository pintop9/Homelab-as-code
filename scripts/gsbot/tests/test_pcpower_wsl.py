import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import pcpower  # noqa: E402
import hermes  # noqa: E402

WIN = ("windows", "10.0.0.2", 2222, "u")


def datas(kb):
    return [b.callback_data for row in kb.inline_keyboard for b in row]


class StuckWsl(unittest.TestCase):
    def test_hanging_status_still_offers_wsl_buttons(self):
        with mock.patch.object(pcpower, "_hosts", return_value=[WIN]), \
             mock.patch.object(pcpower, "_port_open", return_value=True), \
             mock.patch.object(pcpower, "_ssh", return_value=(False, "no answer")):
            entry, info = pcpower.find_running()
            self.assertEqual(entry, WIN)
            self.assertEqual(info, pcpower.STUCK)
            text, kb = pcpower._status_view()
        self.assertIn("stuck", text)
        self.assertIn("pc:ask:wslon", datas(kb))
        self.assertIn("pc:ask:wslrst", datas(kb))
        self.assertIn("pc:ask:rst", datas(kb))

    def test_real_error_is_not_treated_as_stuck(self):
        with mock.patch.object(pcpower, "_hosts", return_value=[WIN]), \
             mock.patch.object(pcpower, "_port_open", return_value=True), \
             mock.patch.object(pcpower, "_ssh", return_value=(False, "the bot's key isn't accepted there.")):
            entry, _ = pcpower.find_running()
        self.assertIsNone(entry)

    def test_reported_stuck_wsl_offers_start(self):
        with mock.patch.object(pcpower, "find_running",
                               return_value=(WIN, "Windows 11, up 1h 2m; WSL Debian stuck; Ollama running")):
            _, kb = pcpower._status_view()
        self.assertIn("pc:ask:wslon", datas(kb))


class HermesWake(unittest.TestCase):
    def test_wake_button_when_all_agents_down(self):
        _, kb = hermes._status_view([("a/hermes", "m")], [False], None)
        self.assertIn("pc:ask:wslon", datas(kb))

    def test_no_wake_button_when_up(self):
        _, kb = hermes._status_view([("a/hermes", "m")], [True], [])
        self.assertTrue(kb is None or "pc:ask:wslon" not in datas(kb))


if __name__ == "__main__":
    unittest.main()
