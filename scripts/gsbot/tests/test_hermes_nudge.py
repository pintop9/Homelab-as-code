import asyncio
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import hermes  # noqa: E402


def task(text, state="completed"):
    parts = [{"text": text}] if text else []
    return {"id": "t", "contextId": "c", "status": {"state": state, "message": {"parts": parts}}}


class Nudge(unittest.TestCase):
    def test_empty_answer_gets_written_up(self):
        with mock.patch.object(hermes, "_turn", return_value=task("Found it: api_log.py line 40.")) as turn:
            t, answer = asyncio.run(hermes._nudge(task("")))
        self.assertEqual(answer, "Found it: api_log.py line 40.")
        self.assertIn("Don't call any more tools", str(turn.call_args))

    def test_still_empty_returns_follow_up(self):
        orig = task("")
        with mock.patch.object(hermes, "_turn", return_value=task("<think>hmm</think>")):
            t, answer = asyncio.run(hermes._nudge(orig))
        self.assertIsNot(t, orig)           # the follow-up's own task: the caller may nudge again
        self.assertEqual(answer, hermes.EMPTY)

    def test_unreachable_keeps_original(self):
        orig = task("")
        with mock.patch.object(hermes, "_turn", side_effect=hermes.HermesUnavailable("down")):
            t, answer = asyncio.run(hermes._nudge(orig))
        self.assertIs(t, orig)
        self.assertEqual(answer, hermes.EMPTY)

    def test_coder_improve_prompt_uses_coder_tools(self):
        p = hermes.IMPROVE_PROMPT_CODER
        for tool in ("code_search", "code_read", "stage_edit", "show_change"):
            self.assertIn(tool, p)
        self.assertNotIn("file_issue", p)


class AnnouncesOnly(unittest.TestCase):
    def test_intent_only_replies(self):
        for a in ["I found potential issues. Let me examine them in detail to find a REAL security problem. "
                  "I'll start with the `shell=True` usages - these are risky if they contain user input.",
                  "I'll search for security and UI issues in the codebase. Let me start with code_search for risky patterns.",
                  "Now I'll check the callers:"]:
            self.assertTrue(hermes.announces_only(a), a)

    def test_real_answers(self):
        for a in ["Nothing real: I checked shell=True in media_host.py (constant args) and owner checks in clean.",
                  "Fixed: html.escape on the title in downloads_view.py line 120.\n```diff\n-a\n+b\n```",
                  "Should I open the pull request?", hermes.EMPTY, ""]:
            self.assertFalse(hermes.announces_only(a), a)

    def test_go_on_uses_same_conversation(self):
        with mock.patch.object(hermes, "_turn", return_value=task("Done: nothing real found.")) as turn:
            t, answer = asyncio.run(hermes._nudge(task("Let me look."), hermes.GO_ON_PROMPT, "Let me look."))
        self.assertEqual(answer, "Done: nothing real found.")
        self.assertIn("Go on", str(turn.call_args))


if __name__ == "__main__":
    unittest.main()
