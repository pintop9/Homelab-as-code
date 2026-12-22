"""/steps (rootsteps.py): asks after a deploy, the card, Run → the root runner's socket, re-ask when
main moved on and the step changed, .env steps never run, owner only."""
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import rootsteps as rs  # noqa: E402

CATALOG = ("ok-step\tpi\t^scripts/a\\.sh$\t5\tscripts/a.sh --refresh\tSay hi\tnothing\n"
           "svc\tpi\t^scripts/hook\\.py$\t5\tsystemctl restart foo\tRestart foo\tnothing\n"
           "env-tok\tenv\t^scripts/b\\.sh$\t1\tSOME_TOKEN\tAdd a token\tremove it\n"
           "manual\tpi\t-\t5\tscripts/a.sh\tBy hand\tnothing\n")


def git(repo, *args):
    return subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args], cwd=repo,
                          capture_output=True, text=True, check=True).stdout.strip()


class FakeMsg(SimpleNamespace):
    pass


class FakeBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, **kw):
        self.sent.append((text, kw.get("reply_markup")))
        return FakeMsg(chat_id=chat_id, message_id=len(self.sent))


class FakeQuery:
    def __init__(self, data, user=42):
        self.data = data
        self.message = SimpleNamespace(text_html="card")
        self.edits, self.answers = [], []
        self.from_user = SimpleNamespace(id=user)

    async def answer(self, text=None, show_alert=False):
        self.answers.append(text)

    async def edit_message_text(self, text, **kw):
        self.edits.append((text, kw.get("reply_markup")))


def buttons(markup):
    return [b.callback_data for row in (markup.inline_keyboard if markup else []) for b in row]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        d = Path(self.tmp.name)
        self.repo = d / "repo"
        (self.repo / "scripts" / "steps").mkdir(parents=True)
        (self.repo / "scripts" / "steps" / "steps.tsv").write_text(CATALOG)
        (self.repo / "scripts" / "a.sh").write_text("echo hi\n")
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "one")
        self.c1 = git(self.repo, "rev-parse", "HEAD")
        self.sock = str(d / "s.sock")
        for name, val in {"REPO_ROOT": str(self.repo), "STATE_FILE": str(d / "state.json"),
                          "DEPLOY_STATE": str(d / "deploy_state.json"), "SOCK": self.sock, "OWNER_ID": 42}.items():
            p = mock.patch.object(rs, name, val)
            p.start()
            self.addCleanup(p.stop)

    def commit(self, path, text):
        f = self.repo / path
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", f"edit {path}")
        return git(self.repo, "rev-parse", "HEAD")

    def deployed(self, old, new):
        Path(rs.DEPLOY_STATE).write_text(json.dumps({"old": old, "new": new, "done": [], "ts": 1}))

    def update(self, data, user=42):
        q = FakeQuery(data, user)
        return SimpleNamespace(callback_query=q, effective_user=q.from_user), q


class FakeRunner:
    """A stand-in for /run/pi-steps.sock: records requests, answers like pi_step_run.py."""
    def __init__(self, path, answer):
        self.path, self.answer, self.got = path, answer, []

    async def __aenter__(self):
        async def handle(reader, writer):
            line = (await reader.readline()).decode().strip()
            self.got.append(line)
            for ln in self.answer(line):
                writer.write((ln + "\n").encode())
            await writer.drain()
            writer.close()
        self.server = await asyncio.start_unix_server(handle, self.path)
        return self

    async def __aexit__(self, *a):
        self.server.close()
        await self.server.wait_closed()


class AfterDeploy(Base):
    def test_asks_only_for_steps_the_change_needs_once(self):
        c2 = self.commit("scripts/a.sh", "echo hello\n")
        c3 = self.commit("scripts/b.sh", "x\n")
        self.deployed(self.c1, c3)
        bot = FakeBot()
        ctx = SimpleNamespace(bot=bot)
        asyncio.run(rs.deploy_job(ctx))
        self.assertEqual(len(bot.sent), 2)
        pi_card, env_card = bot.sent
        self.assertIn("Root step for the Pi", pi_card[0])
        self.assertIn("scripts/a.sh --refresh", pi_card[0])
        self.assertIn(c3[:7], pi_card[0])
        self.assertIn("first run", pi_card[0])
        self.assertEqual(buttons(pi_card[1]), ["rs:run:ok-step", "rs:no:ok-step"])
        # a .env step is never run: no Run button, it says it's yours
        self.assertIn("SOME_TOKEN=", env_card[0])
        self.assertIn("yours to add", env_card[0])
        self.assertEqual(buttons(env_card[1]), ["rs:ok:env-tok"])
        st = rs.load_state()
        self.assertEqual(st["pending"]["ok-step"]["commit"], c3)
        asyncio.run(rs.deploy_job(ctx))                   # same deploy: no second ask
        self.assertEqual(len(bot.sent), 2)
        self.assertTrue(c2)

    def test_a_changed_installer_without_a_row_is_asked_and_runs(self):
        c2 = self.commit("scripts/install-new.sh", "echo hi\n")
        self.deployed(self.c1, c2)
        bot = FakeBot()
        asyncio.run(rs.deploy_job(SimpleNamespace(bot=bot)))
        self.assertEqual(len(bot.sent), 1)
        self.assertIn("Runs: <code>scripts/install-new.sh</code>", bot.sent[0][0])
        self.assertIn("this merge changed it", bot.sent[0][0])
        self.assertEqual(buttons(bot.sent[0][1]), ["rs:run:file-install-new", "rs:no:file-install-new"])
        upd, q = self.update("rs:run:file-install-new")

        async def go():
            async with FakeRunner(rs.SOCK, lambda line: ["hi", "RESULT 0 2"]) as fr:
                await rs.on_callback(upd, SimpleNamespace(bot=bot))
                return fr.got
        self.assertEqual(asyncio.run(go()), [f"run file-install-new {c2}"])
        self.assertIn("✅ Done", q.edits[-1][0])

    def test_nothing_needed(self):
        c2 = self.commit("README.md", "x\n")
        self.deployed(self.c1, c2)
        bot = FakeBot()
        asyncio.run(rs.deploy_job(SimpleNamespace(bot=bot)))
        self.assertEqual(bot.sent, [])
        self.assertEqual(rs.load_state()["seen"], c2)


class Run(Base):
    def ask(self, sid="ok-step"):
        st = rs.load_state()
        asyncio.run(rs._send_card(FakeBot(), st, sid, rs.head()))
        rs.save_state(st)

    def tap(self, data, answer, user=42):
        upd, q = self.update(data, user)

        async def go():
            async with FakeRunner(self.sock, answer) as fr:
                await rs.on_callback(upd, SimpleNamespace(bot=FakeBot()))
                return fr.got
        return asyncio.run(go()), q

    def test_run_sends_the_step_and_commit_and_shows_the_result(self):
        self.ask()
        got, q = self.tap("rs:run:ok-step", lambda line: ["running ok-step", "TOKEN=abc", "hi", "RESULT 0 3"])
        self.assertEqual(got, [f"run ok-step {self.c1}"])
        final = q.edits[-1][0]
        self.assertIn("✅ Done in 3 s", final)
        self.assertIn("hi", final)
        self.assertNotIn("abc", final)
        st = rs.load_state()
        self.assertNotIn("ok-step", st["pending"])
        self.assertEqual(st["last"]["ok-step"]["rc"], 0)
        # next ask: unchanged since its last run
        self.ask()
        text, _ = rs.card(rs.load_state(), rs.catalog_at(self.c1)["ok-step"], self.c1)
        self.assertIn("unchanged since its last run", text)
        c2 = self.commit("scripts/a.sh", "echo changed\n")
        text, _ = rs.card(rs.load_state(), rs.catalog_at(c2)["ok-step"], c2)
        self.assertIn("changed since its last run", text)

    def test_failure_and_refusal(self):
        self.ask()
        _, q = self.tap("rs:run:ok-step", lambda line: ["boom", "RESULT 3 1"])
        self.assertIn("❌ Failed (exit 3)", q.edits[-1][0])
        self.assertEqual(buttons(q.edits[-1][1]), ["rs:ask:ok-step"])
        self.ask()
        _, q = self.tap("rs:run:ok-step", lambda line: ["ERR tracked files have local edits on the Pi"])
        self.assertIn("Not run: tracked files have local edits", q.edits[-1][0])

    def test_main_moved_on_and_step_changed_asks_again(self):
        self.ask()
        c2 = self.commit("scripts/a.sh", "echo different\n")
        got, q = self.tap("rs:run:ok-step", lambda line: ["RESULT 0 1"])
        self.assertEqual(got, [])                                   # nothing ran
        self.assertIn("changed since you were asked", q.edits[-1][0])
        self.assertIn(c2[:7], q.edits[-1][0])
        self.assertEqual(rs.load_state()["pending"]["ok-step"]["commit"], c2)
        got, _ = self.tap("rs:run:ok-step", lambda line: ["RESULT 0 1"])   # second tap runs it
        self.assertEqual(got, [f"run ok-step {c2}"])

    def test_main_moved_on_but_step_same_runs_at_head(self):
        self.ask()
        c2 = self.commit("README.md", "x\n")
        got, _ = self.tap("rs:run:ok-step", lambda line: ["RESULT 0 1"])
        self.assertEqual(got, [f"run ok-step {c2}"])

    def test_not_owner_runs_nothing(self):
        self.ask()
        got, q = self.tap("rs:run:ok-step", lambda line: ["RESULT 0 1"], user=7)
        self.assertEqual(got, [])
        self.assertEqual(q.edits, [])

    def test_no_ask_no_run(self):
        got, q = self.tap("rs:run:ok-step", lambda line: ["RESULT 0 1"])
        self.assertEqual(got, [])
        got, q = self.tap("rs:run:env-tok", lambda line: ["RESULT 0 1"])
        self.assertEqual(got, [])

    def test_env_step_is_never_sent_even_if_pending(self):
        st = rs.load_state()
        st["pending"]["env-tok"] = {"commit": self.c1, "ts": 1}
        rs.save_state(st)
        got, q = self.tap("rs:run:env-tok", lambda line: ["RESULT 0 1"])
        self.assertEqual(got, [])

    def test_runner_not_installed(self):
        self.ask()
        upd, q = self.update("rs:run:ok-step")
        asyncio.run(rs.on_callback(upd, SimpleNamespace(bot=FakeBot())))
        self.assertIn("install-pi-steps.sh", q.edits[-1][0])

    def test_env_step_card_from_the_list(self):
        upd, q = self.update("rs:ask:env-tok")
        bot = FakeBot()
        asyncio.run(rs.on_callback(upd, SimpleNamespace(bot=bot)))
        self.assertIn("SOME_TOKEN=", bot.sent[0][0])
        self.assertEqual(buttons(bot.sent[0][1]), ["rs:ok:env-tok"])
        upd, q = self.update("rs:ok:env-tok")
        q.message.text_html = bot.sent[0][0]
        asyncio.run(rs.on_callback(upd, SimpleNamespace(bot=bot)))
        self.assertNotIn("env-tok", rs.load_state()["pending"])

    def test_bad_callback_data(self):
        got, q = self.tap("rs:run:Bad;Id", lambda line: ["RESULT 0 1"])
        self.assertEqual(got, [])

    def test_list_screen(self):
        async def go():
            async with FakeRunner(self.sock, lambda line: ["OK ready"]):
                return await rs._list_screen()
        text, rows = asyncio.run(go())
        self.assertIn("✅ ready", text)
        self.assertEqual([r[0][1] for r in rows], ["rs:ask:ok-step", "rs:ask:svc", "rs:ask:manual", "rs:ask:env-tok"])
        text, _ = asyncio.run(rs._list_screen())   # no socket
        self.assertIn("not installed yet", text)


if __name__ == "__main__":
    unittest.main()
