"""The Coder's tools in server.py: reading the bot's code, staging edits, opening a pull request.
Run from hermes/ssh-mcp:  python -m unittest discover -s tests
Reads come from a temporary checkout (CODE_SOURCE_DIR); GitHub calls are mocked."""
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server  # noqa: E402

BOT = '''import os


def hello(name):
    return "hi " + name


def bye(name):
    return "bye " + name
'''


class CoderToolsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        d = os.path.join(self.tmp.name, "scripts", "gsbot")
        os.makedirs(d)
        for name, text in {"bot.py": BOT, ".env": "TOKEN=x\n", "state.json": "{}",
                           "README.md": "# bot\nhello\n"}.items():
            with open(os.path.join(d, name), "w", encoding="utf-8") as f:
                f.write(text)
        self.enterContext(patch.object(server, "CODE_SOURCE_DIR", self.tmp.name))
        self.enterContext(patch.dict(server._code, {"base": "", "at": 0.0, "files": {}, "texts": {}}))
        server._change.clear()
        self.addCleanup(server._change.clear)

    def test_only_bot_code_is_visible(self):
        out = server._code_files_sync()
        self.assertIn("scripts/gsbot/bot.py", out)
        self.assertIn("scripts/gsbot/README.md", out)
        self.assertNotIn(".env", out)
        self.assertNotIn("state.json", out)
        for bad in ("scripts/gsbot/.env", "hermes/ssh-mcp/server.py", "scripts/gsbot/../../x.py",
                    "scripts/gsbot/state.json"):
            self.assertTrue(server._code_path(bad)[1].startswith("ERROR"), bad)

    def test_search_and_read(self):
        self.assertIn("scripts/gsbot/bot.py:4: def hello(name):", server._code_search_sync("def hello", ""))
        self.assertIn("no match", server._code_search_sync("nothing_like_this", ""))
        self.assertIn("scripts/gsbot/bot.py:", server._code_search_sync("hello(", ""))   # bad regex: literal
        out = server._code_read_sync("scripts/gsbot/bot.py", 4, 2)
        self.assertIn('4| def hello(name):', out)
        self.assertIn('5|     return "hi " + name', out)

    def test_read_args_the_model_packs_into_start(self):
        # seen in the live trial: start="1270, lines=50" (pydantic refused it as an int)
        self.assertEqual(server._read_args("1270, lines=50", 80), (1270, 50))
        self.assertEqual(server._read_args("1260, lines>", 80), (1260, 80))
        self.assertEqual(server._read_args(5, 20), (5, 20))
        self.assertEqual(server._read_args("", ""), (1, 80))

    def test_stage_show_and_line_number_copies(self):
        out = server._stage_edit_sync("scripts/gsbot/bot.py", '    return "hi " + name',
                                      '    return "hello " + name')
        self.assertIn("staged in change", out)
        self.assertIn('+    return "hello " + name', out)
        # the model pasted code_read's numbers too: still found once
        out = server._stage_edit_sync("scripts/gsbot/bot.py", '9|     return "bye " + name',
                                      '9|     return "goodbye " + name')
        self.assertIn("2 edit(s)", out)
        shown = server._show_change_sync()
        self.assertIn('-    return "bye " + name', shown)
        self.assertIn('+    return "goodbye " + name', shown)
        self.assertIn("scripts/gsbot/bot.py: compiles", shown)
        self.assertIn(server._change["id"], shown)

    def test_refusals(self):
        out = server._stage_edit_sync("scripts/gsbot/bot.py", "    return 'hi' + name", "x")
        self.assertIn("not found", out)
        self.assertIn("closest line is 5", out)
        self.assertIn("appears 2 times", server._stage_edit_sync("scripts/gsbot/bot.py", "(name):", "(n):"))
        out = server._stage_edit_sync("scripts/gsbot/bot.py", "def hello(name):", "def hello(name:")
        self.assertIn("doesn't compile", out)
        self.assertEqual(server._change, {})                      # nothing staged by a failed edit
        self.assertIn("ERROR", server._stage_edit_sync("scripts/gsbot/.env", "TOKEN", "X"))

    def test_an_edit_that_changes_nothing_is_refused(self):
        # 2026-12-17 trial: the Coder staged find == replace and it counted as an edit
        out = server._stage_edit_sync("scripts/gsbot/bot.py", "import os", "import os")
        self.assertIn("changes nothing", out)
        self.assertEqual(server._change, {})

    def test_an_earlier_chats_change_is_said_once(self):
        # kagent opens an MCP session per tool call, so a new chat used to add to the last chat's change
        server._stage_edit_sync("scripts/gsbot/bot.py", '    return "hi " + name', '    return "hello " + name')
        cid = server._change["id"]
        server._change["ts"] -= server.CODE_IDLE + 60
        out = server._stage_edit_sync("scripts/gsbot/bot.py", '    return "bye " + name', '    return "ciao " + name')
        self.assertIn(f"change {cid} from an earlier chat", out)
        self.assertIn("scripts/gsbot/bot.py", out)
        self.assertIn("min ago", out)
        self.assertEqual(server._change["edits"], 1)                # nothing was added
        self.assertIn("doesn't compile", server._stage_edit_sync(   # a bad edit is still reported as bad
            "scripts/gsbot/bot.py", "def bye(name):", "def bye(name:"))
        out = server._stage_edit_sync("scripts/gsbot/bot.py", '    return "bye " + name', '    return "ciao " + name')
        self.assertIn("2 edit(s)", out)                              # asked again: added
        self.assertEqual(server._change["id"], cid)
        for k in ("ts", "warned_at"):                                # idle again (time passes): said again
            server._change[k] -= server.CODE_IDLE + 60
        self.assertIn("earlier chat", server._stage_edit_sync("scripts/gsbot/bot.py", "import os", "import sys"))

    def test_a_warning_nobody_acted_on_expires(self):
        # PR review: chat B is warned and stops; chat C an hour later must be warned too, not add silently
        server._stage_edit_sync("scripts/gsbot/bot.py", '    return "hi " + name', '    return "hello " + name')
        server._change["ts"] -= server.CODE_IDLE + 60
        self.assertIn("earlier chat", server._stage_edit_sync("scripts/gsbot/bot.py", "import os", "import sys"))
        server._change["warned_at"] -= server.CODE_IDLE + 60
        self.assertIn("earlier chat", server._stage_edit_sync("scripts/gsbot/bot.py", "import os", "import sys"))
        self.assertEqual(server._change["edits"], 1)

    def test_pyflakes_lines_moving_is_not_a_new_warning(self):
        if server._flakes("x.py", "import os\n") is None:
            self.skipTest("pyflakes isn't installed")
        old = "import os\nimport os\nprint(os)\n"                  # "redefinition of unused 'os' from line 1"
        self.assertEqual(server._flakes_note("scripts/gsbot/x.py", old, "# moved down\n" + old),
                         "scripts/gsbot/x.py: pyflakes: no warnings fixed or added")

    def test_a_fresh_change_is_not_called_earlier(self):
        server._stage_edit_sync("scripts/gsbot/bot.py", '    return "hi " + name', '    return "hello " + name')
        out = server._stage_edit_sync("scripts/gsbot/bot.py", '    return "bye " + name', '    return "ciao " + name')
        self.assertIn("2 edit(s)", out)

    def test_show_change_says_what_pyflakes_thinks(self):
        if server._flakes("x.py", "import os\n") is None:
            self.skipTest("pyflakes isn't installed")
        server._stage_edit_sync("scripts/gsbot/bot.py", "import os\n\n\ndef hello", "\n\ndef hello")
        shown = server._show_change_sync()
        self.assertIn("pyflakes fixed: 'os' imported but unused", shown)
        self.assertNotIn("NEW warnings", shown)
        self.assertIn("last edit just now", shown)
        server._change.clear()
        server._stage_edit_sync("scripts/gsbot/bot.py", '    return "hi " + name', '    return "hi " + nam')
        self.assertIn("pyflakes NEW warnings: undefined name 'nam'", server._show_change_sync())
        server._change.clear()
        server._stage_edit_sync("scripts/gsbot/README.md", "hello", "hello there")
        self.assertNotIn("pyflakes", server._show_change_sync())   # not Python

    def test_open_pr_refuses_in_local_mode(self):
        server._stage_edit_sync("scripts/gsbot/bot.py", "import os", "import os\nimport sys")
        out = server._open_pr_sync(server._change["id"], "Import sys in the bot", "Needed for x.")
        self.assertIn("local trial mode", out)
        self.assertTrue(server._change)


class OpenPrTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(server, "CODE_SOURCE_DIR", ""))
        self.enterContext(patch.object(server, "_issue_token", return_value="t"))
        server._change.clear()
        server._change.update(id="abc123", base="deadbeef", edits=1, ts=server._ctime.time(), files={
            "scripts/gsbot/bot.py": {"old": BOT, "new": BOT.replace("hi ", "hello "), "blob": "b1"}})
        self.addCleanup(server._change.clear)

    def test_opens_a_pr_from_a_coder_branch_never_main(self):
        calls = []

        def gh(method, path, token, data=None):
            calls.append((method, path, data))
            if path.endswith("/pulls"):
                return 201, {"number": 7, "html_url": "https://github.com/x/pull/7"}
            return 201, {}

        with patch.object(server, "_gh", gh):
            out = server._open_pr_sync("abc123", "Say hello instead of hi", "The greeting was too short.")
        self.assertEqual(out, "opened: #7 https://github.com/x/pull/7 (branch coder/say-hello-instead-of-hi-abc123)")
        self.assertEqual(calls[0][1], "/repos/your-github-user/homelab-as-code/git/refs")
        self.assertEqual(calls[0][2], {"ref": "refs/heads/coder/say-hello-instead-of-hi-abc123", "sha": "deadbeef"})
        self.assertEqual(calls[1][0], "PUT")
        self.assertEqual(calls[1][2]["branch"], "coder/say-hello-instead-of-hi-abc123")
        self.assertEqual(calls[1][2]["sha"], "b1")
        self.assertEqual(calls[2][2]["base"], "main")
        self.assertEqual(calls[2][2]["title"], "[coder] Say hello instead of hi")
        self.assertIn("did not run the bot's tests", calls[2][2]["body"])
        self.assertFalse(any("heads/main" in str(c) for c in calls))
        self.assertEqual(server._change, {})

    def test_token_without_write_access_says_so(self):
        with patch.object(server, "_gh", return_value=(403, {"message": "Resource not accessible"})):
            out = server._open_pr_sync("abc123", "Say hello instead of hi", "The greeting was too short.")
        self.assertIn("Contents: Read and write", out)
        self.assertTrue(server._change)                            # kept, can retry after the token is fixed

    def test_wrong_id_and_vague_title(self):
        self.assertIn("not 'zzz'", server._open_pr_sync("zzz", "Say hello instead of hi", "x"))
        self.assertIn("too vague", server._open_pr_sync("abc123", "fix bug", "x"))


if __name__ == "__main__":
    unittest.main()
