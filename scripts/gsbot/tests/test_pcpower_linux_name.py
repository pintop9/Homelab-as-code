import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import pcpower  # noqa: E402

LIN = ("linux", "10.0.0.2", 22, "u")
WIN = ("windows", "10.0.0.2", 2222, "u")


def texts(kb):
    return [b.text for row in kb.inline_keyboard for b in row]


class OsNames(unittest.TestCase):
    """/pc names each OS by what it reports about itself, and remembers it for when it's off."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / "pc_state.json"
        p = mock.patch.object(pcpower, "STATE_FILE", self.state)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)

    def view(self, entry, status):
        with mock.patch.object(pcpower, "find_running", return_value=(entry, status)):
            return pcpower._status_view()

    def test_shows_the_distro_pc_power_reports(self):
        text, _ = self.view(LIN, "Omarchy, up 3 hours, 28 minutes")
        self.assertIn("<b>🐧 Omarchy</b>", text)
        self.assertIn("up 3 hours, 28 minutes", text)
        self.assertNotIn("Pop!_OS", text)

    def test_pop_os_still_shows_as_pop_os(self):
        text, _ = self.view(LIN, "Pop!_OS 24.04 LTS, up 2 days")
        self.assertIn("<b>🐧 Pop!_OS 24.04 LTS</b>", text)

    def test_windows_names_itself_without_microsoft(self):
        text, kb = self.view(WIN, "Microsoft Windows 11 Pro, up 1h 2m; WSL Debian running; Ollama up")
        self.assertIn("<b>🪟 Windows 11 Pro</b>", text)
        self.assertIn("up 1h 2m; WSL Debian running", text)
        self.assertIn("♻️ Restart WSL", texts(kb))          # WSL state still read from the full line

    def test_remembers_each_os_for_the_other_ones_button(self):
        self.view(LIN, "Omarchy, up 1 hour")
        _, kb = self.view(WIN, "Microsoft Windows 11 Pro, up 1h 2m; WSL Debian stopped; Ollama up")
        self.assertIn("🔁 Reboot into 🐧 Omarchy", texts(kb))
        self.assertEqual(json.loads(self.state.read_text())["names"],
                         {"linux": "Omarchy", "windows": "Windows 11 Pro"})

    def test_a_new_linux_replaces_the_old_name(self):
        self.view(LIN, "Pop!_OS 24.04 LTS, up 2 days")
        self.view(LIN, "Omarchy, up 5 minutes")
        self.assertEqual(pcpower.name("linux"), "🐧 Omarchy")

    def test_confirm_text_uses_the_learned_name(self):
        self.view(LIN, "Omarchy, up 1 hour")
        _, confirm, _ = pcpower.ACTIONS["lin"]
        self.assertEqual(confirm.format(linux=pcpower.plain("linux"), windows=pcpower.plain("windows")),
                         "Reboot into Omarchy?")

    def test_nothing_learned_yet_falls_back(self):
        self.assertEqual(pcpower.name("linux"), "🐧 Linux")
        self.assertEqual(pcpower.plain("windows"), "Windows")
        text, _ = self.view(LIN, "up 5 minutes")
        self.assertIn("<b>🐧 Linux</b>", text)
        self.assertFalse(self.state.exists())

    def test_broken_state_file_is_ignored(self):
        self.state.write_text("{not json")
        self.assertEqual(pcpower.name("linux"), "🐧 Linux")

    def test_name_is_escaped(self):
        text, _ = self.view(LIN, "<b>x</b>, up 1 minute")
        self.assertIn("&lt;b&gt;x&lt;/b&gt;", text)


if __name__ == "__main__":
    unittest.main()
