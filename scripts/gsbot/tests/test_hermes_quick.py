"""Quick asks skip the model's thinking step (hermes_quick.py; qwen3.5 via think-switch), troubleshooting keeps it."""
import unittest
from unittest.mock import patch

import hermes
import hermes_quick as q


class IsQuick(unittest.TestCase):
    def test_status_checks_are_quick(self):
        for ask in ("is jellyfin up?", "is the pi ok?", "Is bazarr OK", "what's downloading at the moment?",
                    "help", "/help", "who are you?", "list containers", "any open issues on github?",
                    "do I have Severance?", "did my last merge deploy to the pi?", "status",
                    "what do you remember about sonarr?", "wie geht es dem Pi?", "is jellyfin down?"):
            with self.subTest(ask=ask):
                self.assertTrue(q.is_quick(ask))

    def test_troubleshooting_keeps_thinking(self):
        for ask in ("sonarr keeps crashing", "the pi feels slow right now, why?", "radarr is stuck, restart it",
                    "is the VPN leaking?", "is sonarr down again?", "plex or jellyfin for outside? pick one",
                    "should I switch my USB drives to RAID 5?", "my /storage drive just went read-only",
                    "warum hängt sonarr?", "run echo hi on the pi", "is it safe to turn the vpn off?",
                    "is it a good idea to leave the pi on?", "is it ok to keep plex running?", ""):
            with self.subTest(ask=ask):
                self.assertFalse(q.is_quick(ask))

    def test_long_or_multi_line_or_alerts_keep_thinking(self):
        self.assertFalse(q.is_quick("is " + "very " * 15 + "jellyfin up?"))
        self.assertFalse(q.is_quick("is jellyfin up?\nit was weird yesterday"))
        self.assertFalse(q.is_quick("AUTOMATIC ALERT: is jellyfin up"))

    def test_mark_and_unmark(self):
        self.assertEqual(q.mark("is jellyfin up?"), "is jellyfin up?\n/no_think")
        self.assertEqual(q.mark("why?", quick=False), "why?\n/think")
        self.assertEqual(q.mark(q.mark("x")), "x\n/no_think")
        self.assertEqual(q.mark(q.mark("x"), quick=False), "x\n/think")
        self.assertEqual(q.unmark(q.mark("is jellyfin up?")), "is jellyfin up?")
        self.assertEqual(q.unmark(q.mark("why?", quick=False)), "why?")
        self.assertEqual(q.unmark("no switch here"), "no switch here")
        self.assertEqual([q.switch_of("a\n/no_think"), q.switch_of("a\n/think"), q.switch_of("a")],
                         [True, False, None])


class BotWiring(unittest.TestCase):
    DIRECT = "http://ollama.ollama.svc.cluster.local:11434"
    SWITCH = "http://think-switch.hermes-tools.svc.cluster.local:11434"
    ROWS = [("kagent/hermes", "qwen3:8b", 16384, DIRECT), ("kagent/coder", "qwen3.5:9b", 24576, DIRECT)]

    def test_quick_ask_only_on_qwen3(self):
        with patch.object(hermes, "_agent_rows", return_value=self.ROWS), patch.object(hermes, "NO_THINK", True):
            self.assertIs(hermes.quick_ask("is jellyfin up?", "kagent/hermes"), True)
            self.assertIsNone(hermes.quick_ask("is jellyfin up?", "kagent/coder"))
            # any other ask says /think, so an earlier /no_think in the chat doesn't carry over
            self.assertIs(hermes.quick_ask("sonarr keeps crashing", "kagent/hermes"), False)

    def test_qwen35_behind_think_switch_gets_the_mark(self):
        rows = [("kagent/hermes", "qwen3.5:9b", 24576, self.SWITCH), ("kagent/coder", "qwen3.5:9b", 24576, self.DIRECT)]
        with patch.object(hermes, "_agent_rows", return_value=rows), patch.object(hermes, "NO_THINK", True):
            self.assertIs(hermes.quick_ask("is jellyfin up?", "kagent/hermes"), True)
            self.assertIs(hermes.quick_ask("sonarr keeps crashing", "kagent/hermes"), False)
            self.assertIsNone(hermes.quick_ask("is jellyfin up?", "kagent/coder"))
            self.assertIsNone(hermes.quick_ask("is jellyfin up?", "kagent/unknown"))

    def test_hermes_in_git_goes_through_think_switch(self):
        # the real manifests: Hermes (qwen3.5) reaches Ollama through think-switch, so quick asks are marked
        self.assertIn("think-switch", next(h for a, _, _, h in hermes._agent_rows() if a == "kagent/hermes"))
        with patch.object(hermes, "NO_THINK", True):
            self.assertIs(hermes.quick_ask("is jellyfin up?", "kagent/hermes"), True)

    def test_switch_off(self):
        with patch.object(hermes, "_agent_rows", return_value=self.ROWS), patch.object(hermes, "NO_THINK", False):
            self.assertIsNone(hermes.quick_ask("is jellyfin up?", "kagent/hermes"))
            self.assertEqual(hermes._message("why?", None, quick=None)["parts"], [{"text": "why?"}])

    def test_follow_up_after_a_quick_ask_thinks_again(self):
        msg = hermes._message("why does sonarr keep crashing?", "ctx", quick=False)
        self.assertEqual(msg["parts"], [{"text": "why does sonarr keep crashing?\n/think"}])
        self.assertEqual(hermes._msg_text(msg), "why does sonarr keep crashing?")
        self.assertIs(hermes._was_quick(msg), False)

    def test_message_carries_switch_but_bot_shows_clean_text(self):
        msg = hermes._message("is jellyfin up?", "ctx", quick=True)
        self.assertEqual(msg["parts"], [{"text": "is jellyfin up?\n/no_think"}])
        self.assertEqual(hermes._msg_text(msg), "is jellyfin up?")
        self.assertIs(hermes._was_quick(msg), True)
        plain = hermes._message("is jellyfin up?", "ctx")
        self.assertEqual(plain["parts"], [{"text": "is jellyfin up?"}])
        self.assertIsNone(hermes._was_quick(plain))

    def test_conversation_title_has_no_switch(self):
        task = {"history": [{"role": "ROLE_USER", "parts": [{"text": "is jellyfin up?\n/no_think"}]}]}
        self.assertEqual(hermes._first_user_text(task), "is jellyfin up?")


if __name__ == "__main__":
    unittest.main()
