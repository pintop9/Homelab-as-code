"""🎛 /features: bot switches (saved, applied to the environment, buttons hidden) and CI switches."""
import os
import tempfile
import unittest
from unittest import mock

import features
import menu


class BotSwitchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "features.json")
        self.env = mock.patch.dict(os.environ, {"FEATURES_FILE": self.path})
        self.env.start()
        self.running = features.RUNNING_OFF
        features.RUNNING_OFF = set()

    def tearDown(self):
        features.RUNNING_OFF = self.running
        self.env.stop()
        self.tmp.cleanup()

    def test_all_on_without_a_file(self):
        self.assertEqual(features.load_off(), set())
        self.assertTrue(features.on("seedbox"))

    def test_saved_switch_is_read_back_and_unknown_ids_dropped(self):
        features.save_off({"seedbox"})
        self.assertEqual(features.load_off(), {"seedbox"})
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write('{"off": ["seedbox", "nope"]}')
        self.assertEqual(features.load_off(), {"seedbox"})

    def test_broken_file_means_all_on(self):
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write("{not json")
        self.assertEqual(features.load_off(), set())

    def test_seedbox_off_sets_its_env_switches_over_dotenv(self):
        features.save_off({"seedbox"})
        with mock.patch.dict(os.environ, {"QBIT_SEEDBOX": "on", "DOWNLOADS_SEEDBOX": "on"}):
            features.apply_env()
            self.assertEqual(os.environ["QBIT_SEEDBOX"], "off")
            self.assertEqual(os.environ["DOWNLOADS_SEEDBOX"], "off")
        self.assertFalse(features.on("seedbox"))

    def test_off_feature_leaves_the_menu_and_the_command_list(self):
        features.RUNNING_OFF = {"seedbox", "codex"}
        labels = [b.text for row in menu.section_keyboard("dl").inline_keyboard for b in row]
        self.assertFalse(any("Seedbox copies" in t for t in labels))
        cmds = {c.command for c in menu.bot_commands()}
        self.assertNotIn("uploads", cmds)
        self.assertNotIn("codex", cmds)
        self.assertIn("downloads", cmds)

    def test_section_with_every_button_off_leaves_home(self):
        features.RUNNING_OFF = {"hermes", "local_ai", "pc"}
        names = [b.text for row in menu.home_keyboard({}).inline_keyboard for b in row]
        self.assertIn("🤖 Local AI & Hermes", names)        # 🚪 Exit AI chat stays
        features.RUNNING_OFF = set()
        self.assertIn("🎛 Features", [b.text for row in menu.more_keyboard().inline_keyboard for b in row])

    def test_every_hidden_button_is_a_menu_button(self):
        for fid, _, _, _, items in features.FEATURES:
            for item in items:
                self.assertIn(item, menu.ITEMS, f"{fid}: {item}")

    def test_screen_marks_changes_waiting_for_a_restart(self):
        text, kb = features.screen({"seedbox"}, {})
        self.assertIn("off after restart", text)
        datas = [b.callback_data for row in kb.inline_keyboard for b in row]
        self.assertIn("ft:rs", datas)
        self.assertTrue(all(len(d.encode()) <= 64 for d in datas))
        text, kb = features.screen(set(), None, "gh isn't signed in")
        self.assertIn("Can't read them", text)
        self.assertNotIn("ft:rs", [b.callback_data for row in kb.inline_keyboard for b in row])


class CiSwitchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict(os.environ, {"FEATURES_FILE": os.path.join(tmp.name, "features.json"),
                                           "CI_SWITCH_REPO": "o/r"})
        env.start()
        self.addCleanup(env.stop)

    def test_on_unless_off(self):
        self.assertTrue(features.ci_is_on("CODEX_REVIEW", ""))
        self.assertTrue(features.ci_is_on("CODEX_REVIEW", "required"))
        self.assertTrue(features.ci_is_on("CODEX_BACKUP", None))
        self.assertFalse(features.ci_is_on("CLAUDE_BACKUP", "OFF"))

    def test_off_sets_and_on_removes_the_variable(self):
        calls = []
        with mock.patch.object(features, "_gh", side_effect=lambda a, **k: calls.append(a) or ""), \
                mock.patch.dict(os.environ, {"CI_SWITCH_REPO": "o/r"}):
            features.ci_set("CODEX_BACKUP", False, None)
            features.ci_set("CODEX_BACKUP", False, "")
            features.ci_set("CODEX_BACKUP", True, "off")
            features.ci_set("CODEX_BACKUP", True, None)
        self.assertEqual(calls, [
            ["api", "-X", "POST", "repos/o/r/actions/variables", "-f", "name=CODEX_BACKUP", "-f", "value=off"],
            ["api", "-X", "PATCH", "repos/o/r/actions/variables/CODEX_BACKUP", "-f", "name=CODEX_BACKUP",
             "-f", "value=off"],
            ["api", "-X", "DELETE", "repos/o/r/actions/variables/CODEX_BACKUP"],
        ])

    def test_read_follows_every_page(self):
        out = '{"name":"CODEX_BACKUP","value":"off"}\n{"name":"DOCS_SYNC_AUTOMERGE","value":"off"}\n'
        with mock.patch.object(features, "_gh", return_value=out) as gh, \
                mock.patch.dict(os.environ, {"CI_SWITCH_REPO": "o/r"}):
            self.assertEqual(features.ci_read(), {"CODEX_BACKUP": "off", "DOCS_SYNC_AUTOMERGE": "off"})
        self.assertIn("--paginate", gh.call_args[0][0])

    def test_only_listed_variables_can_be_switched(self):
        with self.assertRaises(features.GhError):
            features.ci_set("HOSTED_CI", False, "on")

    def test_on_again_puts_back_the_value_it_had(self):
        calls = []
        with mock.patch.object(features, "_gh", side_effect=lambda a, **k: calls.append(a) or ""):
            features.ci_set("CODEX_REVIEW", False, "required")
            features.save_off({"seedbox"})          # a bot switch doesn't lose it
            features.ci_set("CODEX_REVIEW", True, "off")
            features.ci_set("CODEX_REVIEW", False, "")
            features.ci_set("CODEX_REVIEW", True, "off")
        self.assertEqual(calls[1], ["api", "-X", "PATCH", "repos/o/r/actions/variables/CODEX_REVIEW",
                                    "-f", "name=CODEX_REVIEW", "-f", "value=required"])
        self.assertEqual(calls[3], ["api", "-X", "DELETE", "repos/o/r/actions/variables/CODEX_REVIEW"])
        self.assertEqual(features.load_off(), {"seedbox"})

    def test_every_ci_switch_is_read_by_a_workflow_or_ci_switch(self):
        root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
        texts = []
        wf = os.path.join(root, ".github", "workflows")
        for name in os.listdir(wf):
            with open(os.path.join(wf, name), encoding="utf-8") as fh:
                texts.append(fh.read())
        with open(os.path.join(root, "scripts", "ci_switch.py"), encoding="utf-8") as fh:
            texts.append(fh.read())
        blob = "\n".join(texts)
        for var in features.CI_VARS:
            self.assertTrue(f"vars.{var}" in blob or f'"{var}"' in blob, var)


if __name__ == "__main__":
    unittest.main()
