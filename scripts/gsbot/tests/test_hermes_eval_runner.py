"""Regression tests for Hermes's offline eval CLI argument validation."""
import contextlib
import importlib.util
import io
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

EVAL_SCRIPT = Path(__file__).resolve().parents[3] / "hermes" / "evals" / "run_evals.py"
SPEC = importlib.util.spec_from_file_location("hermes_eval_runner", EVAL_SCRIPT)
runner = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(runner)


class EvalFilterTests(unittest.TestCase):
    def run_cli(self, only):
        stderr = io.StringIO()
        with patch.object(sys, "argv", ["run_evals.py", "--url", "http://localhost:8083", "--only", only]):
            with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as raised:
                runner.main()
        self.assertEqual(raised.exception.code, 2)
        return stderr.getvalue()

    def test_unknown_question_id_is_an_error(self):
        self.assertIn("unknown question id(s): typo", self.run_cli("typo"))

    def test_empty_selection_is_an_error(self):
        self.assertIn("--only must name at least one question id", self.run_cli(", ,"))


if __name__ == "__main__":
    unittest.main()
