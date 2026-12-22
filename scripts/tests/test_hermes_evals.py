"""Speed numbers in hermes/evals/run_evals.py: tool calls, kagent token usage and the run summary."""
import importlib.util
import unittest
from pathlib import Path

PATH = Path(__file__).resolve().parents[2] / "hermes" / "evals" / "run_evals.py"
spec = importlib.util.spec_from_file_location("run_evals", PATH)
ev = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ev)


def usage_meta(prompt, output):
    return {ev.USAGE: {"promptTokenCount": prompt, "candidatesTokenCount": output,
                       "totalTokenCount": prompt + output}}


class ToolCalls(unittest.TestCase):
    def test_counts_every_call_including_repeats(self):
        task = {"history": [
            {"parts": [{"data": {"name": "pi_checkup", "args": {}}}]},
            {"parts": [{"data": {"name": "pi_checkup", "response": "ok"}}]},
            {"parts": [{"data": {"name": "container_check", "args": {"container": "sonarr"}}}]},
            {"parts": [{"data": {"name": "pi_checkup", "args": {}}}]},
        ]}
        self.assertEqual(ev.tool_calls(task), 3)

    def test_counts_nested_function_call(self):
        task = {"history": [{"parts": [{"data": {"function_call": {"name": "recall", "args": {}}}}]}]}
        self.assertEqual(ev.tool_calls(task), 1)
        self.assertEqual(ev.tool_names(task), ["recall"])

    def test_no_calls(self):
        self.assertEqual(ev.tool_calls({"artifacts": [{"parts": [{"text": "hi"}]}]}), 0)


class Usage(unittest.TestCase):
    def test_largest_model_call_wins(self):
        task = {"history": [{"metadata": usage_meta(9000, 120)}, {"metadata": usage_meta(12000, 300)}],
                "artifacts": [{"metadata": usage_meta(11000, 40)}]}
        self.assertEqual(ev.usage(task), {"prompt": 12000, "output": 300, "total": 12300})

    def test_reads_status_message(self):
        task = {"status": {"message": {"metadata": usage_meta(500, 5)}}}
        self.assertEqual(ev.usage(task)["prompt"], 500)

    def test_missing_or_bad_metadata(self):
        self.assertEqual(ev.usage({}), {})
        self.assertEqual(ev.usage({"artifacts": [{"metadata": {ev.USAGE: {"totalTokenCount": "x"}}}]}), {})


class Summary(unittest.TestCase):
    def test_fixed_load_comes_from_tool_free_questions(self):
        cases = [{"id": "who-are-you", "tools_none": True}, {"id": "pi-ok"}]
        results = [
            {"id": "who-are-you", "seconds": 4.0, "prompt_tokens": 14000, "tool_calls": 0},
            {"id": "pi-ok", "seconds": 30.0, "prompt_tokens": 19000, "tool_calls": 2},
        ]
        line = ev.summary(results, cases, 2)
        self.assertIn("2/2 passed", line)
        self.assertIn("median 30s per question", line)
        self.assertIn("fixed load 14000 tokens", line)

    def test_no_usage_keeps_old_line(self):
        line = ev.summary([{"id": "a", "seconds": 5.0}], [{"id": "a"}], 1)
        self.assertEqual(line, "1/1 passed, median 5s per question")

    def test_tool_free_question_that_used_tools_is_not_the_fixed_load(self):
        cases = [{"id": "who-are-you", "tools_none": True}]
        results = [{"id": "who-are-you", "seconds": 9.0, "prompt_tokens": 16000, "tool_calls": 1}]
        self.assertNotIn("fixed load", ev.summary(results, cases, 0))


if __name__ == "__main__":
    unittest.main()
