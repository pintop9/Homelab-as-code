"""The Claude fallback: cheapest model by default, no `fallbacks` for Haiku (it returns a 400)."""
import asyncio
import sys
import types
import unittest
from unittest.mock import patch

import local_ai


class _Resp:
    stop_reason = "end_turn"
    content = [types.SimpleNamespace(type="text", text="hi")]


def _fake_anthropic(calls):
    class _Messages:
        async def create(self, **kw):
            calls.append(kw)
            return _Resp()

    class AsyncAnthropic:
        def __init__(self):
            self.beta = types.SimpleNamespace(messages=_Messages())

    mod = types.ModuleType("anthropic")
    mod.AsyncAnthropic = AsyncAnthropic
    for name in ("AuthenticationError", "RateLimitError", "APIStatusError", "APIConnectionError"):
        setattr(mod, name, type(name, (Exception,), {}))
    return mod


class ClaudeFallback(unittest.TestCase):
    def run_claude(self, model, schema=None):
        calls = []
        with patch.dict(sys.modules, {"anthropic": _fake_anthropic(calls)}), \
                patch.object(local_ai, "FB_MODEL", model):
            text = asyncio.run(local_ai._claude([{"role": "user", "content": "x"}], "sys", schema))
        self.assertEqual(text, "hi")
        return calls[0]

    def test_default_is_haiku(self):
        import importlib
        import os
        env = {k: v for k, v in os.environ.items() if k != "LOCAL_AI_FALLBACK_MODEL"}
        with patch.dict(os.environ, env, clear=True):
            mod = importlib.reload(local_ai)
            self.assertEqual(mod.FB_MODEL, "claude-haiku-5-5")
        importlib.reload(local_ai)

    def test_haiku_gets_no_server_fallback(self):
        kw = self.run_claude("claude-haiku-5-5")
        self.assertEqual(kw["model"], "claude-haiku-5-5")
        self.assertNotIn("fallbacks", kw)
        self.assertNotIn("betas", kw)

    def test_other_models_keep_server_fallback(self):
        kw = self.run_claude("claude-sonnet-5-5")
        self.assertEqual(kw["fallbacks"], "default")
        self.assertIn("server-side-fallback-2026-07-01", kw["betas"])

    def test_schema_still_sent_on_haiku(self):
        kw = self.run_claude("claude-haiku-5-5", schema={"type": "object"})
        self.assertEqual(kw["output_config"]["format"]["type"], "json_schema")


if __name__ == "__main__":
    unittest.main()
