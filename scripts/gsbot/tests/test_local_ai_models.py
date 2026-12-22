"""Auto mode never picks a model from before 2025 (issue #115: mistral:7b, 2023)."""
import unittest
from unittest.mock import patch

import local_ai


def _tags(*names):
    return [{"name": n} for n in names]        # newest download first, as installed_models() sorts


class AutoPick(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(local_ai, "_choice", ""))

    def pick(self, installed, loaded=()):
        with patch.object(local_ai, "installed_models", return_value=_tags(*installed)), \
                patch.object(local_ai, "_http", return_value={"models": [{"name": n} for n in loaded]}):
            return local_ai.resolve_model()

    def test_old_model_on_the_gpu_is_skipped(self):
        self.assertEqual(self.pick(["mistral:7b", "qwen3:8b"], loaded=["mistral:7b"]), "qwen3:8b")

    def test_hermes_tool_model_is_not_the_chat_model(self):
        self.assertEqual(self.pick(["hermes3-it:latest", "hermes3:8b", "gemma3:4b"], loaded=["hermes3-it"]), "gemma3:4b")

    def test_newest_current_model_wins(self):
        self.assertEqual(self.pick(["llama3.1:8b", "qwen3:8b", "gemma3:4b"]), "qwen3:8b")

    def test_only_old_models_still_answers(self):
        self.assertEqual(self.pick(["mistral:7b"]), "mistral:7b")

    def test_explicit_choice_is_respected(self):
        with patch.object(local_ai, "_choice", "mistral:7b"):
            self.assertEqual(self.pick(["qwen3:8b", "mistral:7b"]), "mistral:7b")

    def test_family_match_is_exact(self):
        self.assertTrue(local_ai.is_outdated("mistral:7b"))
        self.assertTrue(local_ai.is_outdated("library/llama3.1:8b"))
        self.assertFalse(local_ai.is_outdated("mistral-small3.2:24b"))      # 2025
        self.assertFalse(local_ai.is_outdated("qwen3:8b"))
        self.assertFalse(local_ai.is_outdated("gemma3:4b"))


if __name__ == "__main__":
    unittest.main()


class ReuseLoadedModel(unittest.TestCase):
    """/ai and autodiag must not reload Hermes's model with another context size (a cold next reply)."""

    def chat(self, ps):
        sent = {}

        def http(path, body=None, timeout=5):
            if path == "/api/ps":
                return {"models": ps}
            sent.update(body or {})
            return {"message": {"content": "ok"}}
        with patch.object(local_ai, "resolve_model", return_value="qwen3:8b"), \
                patch.object(local_ai, "_http", side_effect=http):
            self.assertEqual(local_ai._ollama_chat([{"role": "user", "content": "hi"}]), "ok")
        return sent

    def test_loaded_model_keeps_its_context_and_keep_alive(self):
        sent = self.chat([{"name": "qwen3:8b", "context_length": 16384}])
        self.assertEqual(sent["options"], {"num_ctx": 16384})
        self.assertNotIn("keep_alive", sent)

    def test_model_not_loaded_uses_our_keep_alive(self):
        sent = self.chat([{"name": "qwen3.5:9b", "context_length": 24576}])
        self.assertEqual(sent["keep_alive"], local_ai.KEEP_ALIVE)
        self.assertNotIn("options", sent)

    def test_ollama_without_context_length(self):
        sent = self.chat([{"name": "qwen3:8b"}])
        self.assertIn("keep_alive", sent)
