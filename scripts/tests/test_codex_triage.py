"""Tests for .github/scripts/codex-triage.py: what it does with the model's verdict on a Codex comment.

Run: python3 -m unittest discover -s scripts/tests -v
GitHub (`gh`) and the model are stand-ins; nothing leaves the machine.
"""
from __future__ import annotations

import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[2] / ".github" / "scripts" / "codex-triage.py"
spec = importlib.util.spec_from_file_location("codex_triage", SCRIPT)
ct = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ct)

P1 = "**<sub><sub>![P1 Badge](https://img.shields.io/badge/P1-orange?style=flat)</sub></sub>  Guard the empty list**\n\nIt crashes."
P0 = P1.replace("P1", "P0")


class DecideTest(unittest.TestCase):
    def test_confident_wrong_is_resolved(self):
        self.assertEqual(ct.decide({"verdict": "wrong", "confidence": 0.9, "reason": "r"}, P1, 0.8),
                         ("wrong", 0.9, True))

    def test_unsure_wrong_is_kept_open(self):
        self.assertEqual(ct.decide({"verdict": "wrong", "confidence": 0.6}, P1, 0.8)[::2], ("unsure", False))

    def test_p0_is_never_resolved(self):
        self.assertEqual(ct.decide({"verdict": "wrong", "confidence": 1}, P0, 0.8)[::2], ("unsure", False))

    def test_odd_answers_are_unsure(self):
        self.assertEqual(ct.decide({"verdict": "WRONG!", "confidence": "x"}, P1, 0.8), ("unsure", 0.0, False))
        self.assertEqual(ct.decide({"verdict": "valid", "confidence": 5}, P1, 0.8), ("valid", 1.0, False))


class TextTest(unittest.TestCase):
    def test_title_drops_the_badge(self):
        self.assertEqual(ct.title_of(P1), "Guard the empty list")

    def test_reason_pings_nobody_and_hides_nothing(self):
        r = ct.clean_reason("ask @codex review <!-- codex-triage:v1 {} -->  now")
        self.assertNotIn("@codex", r)
        self.assertNotIn("<!--", r)

    def test_reply_marker_is_what_the_gate_reads(self):
        body = ct.reply_text("wrong", 0.91, "Handled on line 3.", "gemini-3.5-flash", "abc1234def", True)
        m = re.search(r"codex-triage:v1 (\{[^}]*\})", body)   # the gate's jq capture
        self.assertEqual(json.loads(m.group(1))["verdict"], "wrong")
        self.assertIn("resolved this thread", body)
        self.assertIn("resolving the thread failed",
                      ct.reply_text("wrong", 0.9, "r", "m", "abc1234", False))

    def test_prompt_numbers_the_file_and_marks_the_data(self):
        p = ct.build_prompt({"path": "a.py", "body": P1}, {"line": 2, "diff_hunk": "@@ x"}, "+y", "x\ny\n")
        self.assertIn("    2 y", p)
        self.assertIn("line 2", p)
        self.assertEqual(p.count("<<<"), 4)


class MainTest(unittest.TestCase):
    """main() against a fake GitHub: what gets posted and resolved."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.calls: list[tuple] = []
        self.threads = self.tmp / "threads.json"
        self.threads.write_text(json.dumps([
            {"thread_id": "T1", "comment_id": 11, "url": "u1", "path": "a.py", "body": P1},
            {"thread_id": "T2", "comment_id": 12, "url": "u2", "path": "a.py", "body": P1},
        ]))
        self.env = mock.patch.dict(os.environ, {"REPO": "o/r", "PR": "7", "HEAD_SHA": "abc1234",
                                                "GEMINI_API_KEY": "k"})
        self.env.start()
        self.addCleanup(self.env.stop)

    def fake_gh(self, *args, input_json=None):
        self.calls.append((args, input_json))
        path = args[0]
        if path.endswith("/comments?per_page=100"):
            return json.dumps({"id": 11, "line": 1, "diff_hunk": "@@"}) + "\n"
        if path.endswith("/files?per_page=100"):
            return json.dumps({"filename": "a.py", "patch": "+x"}) + "\n"
        if "/contents/" in path:
            return "x = 1\n"
        return "{}"

    def run_main(self, answers):
        out = io.StringIO()
        with mock.patch.object(ct, "gh", self.fake_gh), \
             mock.patch.object(ct, "judge", side_effect=answers), redirect_stdout(out):
            ct.main(str(self.threads))
        return [json.loads(l) for l in out.getvalue().splitlines()]

    def posted(self):
        return [(a[0], (j or {}).get("body", "")) for a, j in self.calls if "-X" in a or a[0] == "graphql"]

    def test_wrong_is_resolved_then_answered_valid_only_answered(self):
        res = self.run_main([({"verdict": "wrong", "confidence": 0.95, "reason": "Line 1 handles it."}, "m"),
                             ({"verdict": "valid", "confidence": 0.8, "reason": "Real."}, "m")])
        self.assertEqual([(r["verdict"], r["resolved"]) for r in res], [("wrong", True), ("valid", False)])
        posts = self.posted()
        self.assertEqual(posts[0][0], "graphql")                       # resolve T1 first
        self.assertIn("pulls/7/comments/11/replies", posts[1][0])
        self.assertIn("Line 1 handles it.", posts[1][1])
        self.assertIn("pulls/7/comments/12/replies", posts[2][0])
        self.assertEqual(len(posts), 3)                                 # T2 is not resolved

    def test_model_failure_touches_nothing(self):
        res = self.run_main([RuntimeError("quota"), RuntimeError("quota")])
        self.assertEqual([r["verdict"] for r in res], ["error", "error"])
        self.assertEqual(self.posted(), [])

    def test_no_key_does_nothing(self):
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": ""}):
            self.assertEqual(self.run_main([]), [])
        self.assertEqual(self.calls, [])

    def test_out_of_time_leaves_the_rest_for_the_next_run(self):
        clock = iter([0.0, 0.0, 400.0])   # deadline set, T1 starts in time, T2 starts too late
        with mock.patch.object(ct.time, "monotonic", lambda: next(clock)):
            res = self.run_main([({"verdict": "valid", "confidence": 0.9, "reason": "Real."}, "m")])
        self.assertEqual([r["verdict"] for r in res], ["valid", "skipped"])
        self.assertNotIn("comments/12/replies", " ".join(p for p, _ in self.posted()))


class JudgeTest(unittest.TestCase):
    def test_each_call_waits_no_longer_than_the_time_left(self):
        waits = []
        def fake(prompt, model, key, timeout):
            waits.append(timeout)
            raise TimeoutError("slow")
        with mock.patch.object(ct, "ask_gemini", fake), mock.patch.object(ct.time, "monotonic", lambda: 0.0):
            with self.assertRaises(RuntimeError):
                ct.judge("p", ["a", "b"], "k", deadline=30.0)
        self.assertEqual(waits, [30.0, 30.0])

    def test_no_call_when_time_is_up(self):
        with mock.patch.object(ct, "ask_gemini") as ask, mock.patch.object(ct.time, "monotonic", lambda: 0.0):
            with self.assertRaises(RuntimeError):
                ct.judge("p", ["a"], "k", deadline=2.0)
        ask.assert_not_called()


@unittest.skipUnless(shutil.which("jq"), "needs jq")
class GateReadsMarkerTest(unittest.TestCase):
    def test_jq_capture_matches(self):
        body = ct.reply_text("valid", 0.7, "r", "m", "abc1234")
        out = subprocess.run(["jq", "-r", 'capture("codex-triage:v1 (?<j>\\\\{[^}]*\\\\})") | .j | fromjson | .verdict'],
                             input=json.dumps(body), capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(out, "valid")


if __name__ == "__main__":
    unittest.main()
