"""/steps (rootsteps.py): asks after a deploy, the card, Run → the root runner's socket, re-ask when
main moved on and the step changed, .env steps never run, owner only."""
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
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

    def test_a_deploy_the_bot_never_saw_is_asked_about_with_the_next_one(self):
        # 2026-12-24: #483's deploy, then its docs commit a minute later; only the second was in the file
        self.deployed(self.c1, self.c1)
        st = rs.load_state()
        st["seen"] = self.c1
        rs.save_state(st)
        c2 = self.commit("scripts/a.sh", "echo hello\n")       # the deploy that needs a step...
        c3 = self.commit("README.md", "docs\n")                # ...and the one that overwrote its record
        self.deployed(c2, c3)
        bot = FakeBot()
        asyncio.run(rs.deploy_job(SimpleNamespace(bot=bot)))
        self.assertEqual(len(bot.sent), 1)                     # a.sh's step; the docs commit alone needs none
        self.assertIn("scripts/a.sh --refresh", bot.sent[0][0])
        self.assertEqual(rs.load_state()["seen"], c3)

    def test_after_a_rollback_only_this_deploy_counts(self):
        c2 = self.commit("scripts/a.sh", "echo hello\n")
        st = rs.load_state()
        st["seen"] = c2                                        # asked about c2, then the Pi went back to c1
        rs.save_state(st)
        git(self.repo, "reset", "-q", "--hard", self.c1)
        c3 = self.commit("README.md", "docs\n")                # c2 is not behind c3
        self.deployed(self.c1, c3)
        bot = FakeBot()
        asyncio.run(rs.deploy_job(SimpleNamespace(bot=bot)))
        self.assertEqual(bot.sent, [])
        self.assertEqual(rs.load_state()["seen"], c3)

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
        got, q = self.tap("rs:run:ok-step", lambda line: ["running ok-step", "TOKEN=s3cret-xyz", "hi", "RESULT 0 3"])
        self.assertEqual(got, [f"run ok-step {self.c1}"])
        final = q.edits[-1][0]
        self.assertIn("✅ Done in 3 s", final)
        self.assertIn("hi", final)
        self.assertNotIn("s3cret-xyz", final)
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
        self.assertIn("Nothing is waiting for you", text)
        data = [b[1] for r in rows for b in r]
        self.assertEqual(data, ["rs:menu:pi", "rs:menu:yours", "rs:list"])     # one menu per machine, not a button per step
        text, _ = asyncio.run(rs._list_screen())   # no socket
        self.assertIn("not installed yet", text)

    def test_menu_lists_a_machines_steps_with_numbers(self):
        st = rs.load_state()
        st["last"]["svc"] = {"commit": self.c1, "ts": 1_800_000_000, "rc": 0}
        rs.save_state(st)
        text, rows = asyncio.run(rs._menu_screen("pi"))
        self.assertIn("<b>1.</b> Say hi", text)
        self.assertIn("never run from here", text)
        self.assertIn("<b>2.</b> Restart foo", text)
        self.assertIn("✅ ", text)
        self.assertEqual([b for r in rows for b in r],
                         [("1", "rs:ask:ok-step"), ("2", "rs:ask:svc"), ("3", "rs:ask:manual"), ("⬅️ Back", "rs:list")])
        text, rows = asyncio.run(rs._menu_screen("yours"))
        self.assertIn("a setting for .env", text)
        self.assertEqual(rows[0], [("1", "rs:ask:env-tok")])
        upd, q = self.update("rs:menu:pi")
        asyncio.run(rs.on_callback(upd, SimpleNamespace(bot=FakeBot())))
        self.assertIn("Say hi", q.edits[-1][0])
        self.assertIn("rs:ask:ok-step", buttons(q.edits[-1][1]))
        upd, q = self.update("rs:menu:nonsense")                 # an unknown machine: nothing is shown
        asyncio.run(rs.on_callback(upd, SimpleNamespace(bot=FakeBot())))
        self.assertEqual(q.edits, [])


class Waiting(Base):
    """The overview lists only what is still to do."""

    def ask(self, sid, ts, **extra):
        st = rs.load_state()
        st["pending"][sid] = {"commit": rs.head(), "ts": ts, "msg": [42, 1], **extra}
        rs.save_state(st)

    def ran(self, sid, ts, rc=0, commit=None):
        st = rs.load_state()
        st["last"][sid] = {"commit": commit or rs.head(), "ts": ts, "rc": rc}
        rs.save_state(st)

    def screen(self):
        return asyncio.run(rs._list_screen())

    def test_a_step_that_ran_fine_after_it_was_asked_leaves_the_list(self):
        self.ask("ok-step", 1000)
        self.ran("ok-step", 2000)
        text, rows = self.screen()
        self.assertIn("Taken off the list, no longer needed: Say hi", text)
        self.assertIn("Nothing is waiting for you", text)
        self.assertEqual(rs.load_state()["pending"], {})
        self.assertNotIn("Taken off", self.screen()[0])            # said once

    def test_asked_again_but_nothing_it_installs_changed_leaves_too(self):
        self.ran("ok-step", 1000)
        self.commit("scripts/unrelated.sh", "x\n")
        self.ask("ok-step", 2000)
        self.assertIn("Nothing is waiting", self.screen()[0])

    def test_asked_again_after_its_script_changed_stays(self):
        self.ran("ok-step", 1000)
        self.commit("scripts/a.sh", "echo changed\n")
        self.ask("ok-step", 2000)
        text, rows = self.screen()
        self.assertIn("<b>1.</b> Say hi", text)
        self.assertIn("Waiting for you</b> (1)", text)
        self.assertEqual(rows[0], [("1", "rs:ask:ok-step")])

    def test_a_failed_or_stuck_step_stays_and_says_why(self):
        self.ask("ok-step", time.time() - 3 * 86400, running=True, started=time.time() - 3 * 86400)
        self.ask("svc", time.time() - 100)
        self.ran("svc", time.time() - 50, rc=1)
        text, rows = self.screen()
        self.assertIn("asked 3 days ago · started, but no result came back", text)
        self.assertIn("asked today · failed last time", text)
        self.assertEqual(rows[0], [("1", "rs:ask:ok-step"), ("2", "rs:ask:svc")])

    def test_a_step_whose_message_could_not_be_sent_is_still_listed_until_done(self):
        class Offline(FakeBot):
            async def send_message(self, *a, **k):
                raise RuntimeError("Timed out")
        c2 = self.commit("scripts/a.sh", "echo hello\n")
        self.deployed(self.c1, c2)
        asyncio.run(rs.deploy_job(SimpleNamespace(bot=Offline())))
        self.assertIn("ok-step", rs.load_state()["pending"])          # no card went out, but it is not lost
        text, rows = self.screen()
        self.assertIn("<b>1.</b> Say hi", text)
        self.assertIn("you were not told", text)
        self.assertEqual(rows[0], [("1", "rs:ask:ok-step")])
        self.ran("ok-step", time.time() + 5)                          # done: off the list
        self.assertIn("Nothing is waiting", self.screen()[0])

    def test_the_list_still_shows_when_the_catalog_cannot_be_read(self):
        self.ask("ok-step", time.time())
        with mock.patch.object(rs, "head", return_value=""):       # the repo can't be read just now
            text, rows = self.screen()
        self.assertIn("Waiting for you</b> (1)", text)
        self.assertIn("ok-step", text)                             # its id: the title can't be looked up
        self.assertEqual(rows[0], [("1", "rs:ask:ok-step")])
        self.assertIn("ok-step", rs.load_state()["pending"])       # and nothing was taken off blind

    def test_a_long_screen_is_cut_at_a_line_never_inside_a_tag(self):
        lines = ["<b>head</b>"] + [f"<b>{i}.</b> " + "x" * 200 + "\n      <i>asked today</i>" for i in range(40)]
        text = rs._fit(lines)
        self.assertLess(len(text), 4096)
        self.assertTrue(text.endswith("<i>… cut, too long for one message</i>"))
        for tag in ("b", "i"):
            self.assertEqual(text.count(f"<{tag}>"), text.count(f"</{tag}>"))
        self.assertEqual(rs._fit(["a", "b"]), "a\nb")

    def test_a_step_the_catalog_dropped_leaves(self):
        self.ask("long-gone", 1000)
        text, _ = self.screen()
        self.assertIn("Nothing is waiting", text)

    def test_grouped_by_machine_then_yours(self):
        self.ask("env-tok", time.time())
        self.ask("ok-step", time.time())
        text, rows = self.screen()
        self.assertLess(text.index("🍓 Pi\n"), text.index("🖐 Yours\n"))
        self.assertLess(text.index("Say hi"), text.index("Add a token"))
        self.assertEqual(rows[0], [("1", "rs:ask:ok-step"), ("2", "rs:ask:env-tok")])   # numbers follow the text


PC_CATALOG = CATALOG + (
    "pc-wsl\twsl\t^hermes/a\\.sh$\t5\thermes/a.sh --refresh\tRefresh WSL\tnothing\n"
    "pc-pop\tlinux@gaming\t^pc/b\\.sh$\t5\tpc/b.sh --refresh\tRefresh Pop\tnothing\n"
    "man-x\tmanual@gaming\t^pc/c\\.sh$\t5\tsudo bash pc/c.sh\tSet up c\tremove it\n")
MAC = "aa:bb:cc:dd:ee:ff"


class PC(Base):
    """PC steps go over SSH (a fake ssh here) with each PC's own key; Run wakes the PC when it's off."""
    def setUp(self):
        super().setUp()
        (self.repo / "scripts" / "steps" / "steps.tsv").write_text(PC_CATALOG)
        (self.repo / "hermes").mkdir()
        (self.repo / "hermes" / "a.sh").write_text("echo hi\n")
        (self.repo / "pc").mkdir()
        (self.repo / "pc" / "b.sh").write_text("echo hi\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "pc")
        self.c1 = git(self.repo, "rev-parse", "HEAD")
        d = self.d = Path(self.tmp.name)
        (d / "pc_steps_gaming_windows_ed25519").write_text("k")
        (d / "pc_steps_gaming_linux_ed25519").write_text("k")
        self.reg = d / "pc_steps_hosts"
        self.reg.write_text(f"gaming windows 192.0.2.10 22 me {MAC} 192.0.2.255\n"
                            f"gaming linux 192.0.2.10 2222 me {MAC} 192.0.2.255\n")
        self.got, self.answer = d / "ssh-got", d / "ssh-answer"
        self.answer.write_text("running pc-wsl\nhi\nRESULT 0 4\n")
        fake = d / "fake-ssh"
        self.stdin = d / "ssh-stdin"
        fake.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> {self.got}\ncat > {self.stdin}\ncat {self.answer}\n')
        fake.chmod(0o755)
        self.up = {22: True, 2222: False, 23: True}
        self.wol = []
        for name, val in {"SSH_DIR": str(d), "PC_REG": str(self.reg), "PC_SSH": str(fake), "WAKE_WAIT": 60,
                          "port_open": lambda h, p, timeout=2.0: self.up.get(p, False),
                          "send_wol": lambda mac, b: self.wol.append((mac, b))}.items():
            p = mock.patch.object(rs, name, val)
            p.start()
            self.addCleanup(p.stop)

    def add_pad(self):
        (self.d / "pc_steps_pad_windows_ed25519").write_text("k")
        with open(self.reg, "a") as f:
            f.write("pad windows 192.0.2.11 23 owner - -\n")

    def run_tap(self, key="pc-wsl@gaming", sid="pc-wsl"):
        st = rs.load_state()
        bot = FakeBot()
        asyncio.run(rs._send_card(bot, st, sid, rs.head()))
        rs.save_state(st)
        upd, q = self.update(f"rs:run:{key}")
        with mock.patch("asyncio.sleep", mock.AsyncMock()):
            asyncio.run(rs.on_callback(upd, SimpleNamespace(bot=FakeBot())))
        sent = self.got.read_text().splitlines() if self.got.exists() else []
        self.cards = bot.sent
        return sent, q

    def test_keys(self):
        self.assertEqual(rs.split_key("pc-wsl@gaming"), ("pc-wsl", "gaming"))
        self.assertEqual(rs.split_key("pc-wsl@"), ("pc-wsl", ""))
        self.assertEqual(rs.split_key("ok-step"), ("ok-step", None))
        for bad in ("Bad;Id", "a@b@c", "ok-step@Gaming", "x"):
            with self.assertRaises(ValueError):
                rs.split_key(bad)

    def test_a_file_the_step_names_counts_as_a_change(self):
        step = rs.catalog_at(self.c1)["pc-wsl"]
        c2 = self.commit("README.md", "x\n")
        self.assertFalse(rs.changed_between(self.c1, c2, step))
        step = dict(step, when=r"^hermes/(a\.sh|lib\.py)$")
        c3 = self.commit("hermes/lib.py", "x\n")
        self.assertTrue(rs.changed_between(c2, c3, step))

    def test_card_says_which_pc_and_wakes(self):
        text, rows = rs.card(rs.load_state(), rs.catalog_at(self.c1)["pc-wsl"], self.c1, pc="gaming")
        self.assertIn("Root step in WSL on the gaming PC", text)
        self.assertIn("wakes it", text)
        self.assertEqual(buttons(rs._markup(rows)), ["rs:run:pc-wsl@gaming", "rs:no:pc-wsl@gaming"])
        text, _ = rs.card(rs.load_state(), rs.catalog_at(self.c1)["pc-pop"], self.c1, pc="gaming")
        self.assertIn("Root step on Omarchy on the gaming PC", text)

    def test_one_card_per_pc(self):
        self.add_pad()
        st = rs.load_state()
        bot = FakeBot()
        asyncio.run(rs._send_card(bot, st, "pc-wsl", rs.head()))
        self.assertEqual([buttons(m)[0] for _, m in bot.sent], ["rs:run:pc-wsl@gaming", "rs:run:pc-wsl@pad"])
        self.assertIn("NpuLaptop", bot.sent[1][0])
        self.assertEqual(sorted(st["pending"]), ["pc-wsl@gaming", "pc-wsl@pad"])
        bot = FakeBot()      # a step for one PC asks only there
        asyncio.run(rs._send_card(bot, st, "pc-pop", rs.head()))
        self.assertEqual([buttons(m)[0] for _, m in bot.sent], ["rs:run:pc-pop@gaming"])

    def test_run_goes_over_that_pcs_key(self):
        sent, q = self.run_tap()
        self.assertEqual(len(sent), 1)
        self.assertIn(f"-i {self.d}/pc_steps_gaming_windows_ed25519 -p 22", sent[0])
        self.assertIn("StrictHostKeyChecking=yes", sent[0])
        self.assertIn("HostKeyAlias=pcsteps-gaming-windows", sent[0])
        self.assertTrue(sent[0].endswith(f"me@192.0.2.10 run pc-wsl {self.c1}"), sent[0])
        self.assertIn("✅ Done in 4 s", q.edits[-1][0])
        self.assertEqual(rs.load_state()["last"]["pc-wsl@gaming"]["rc"], 0)

    def test_a_wsl_step_sends_nothing_on_stdin(self):
        self.run_tap()
        self.assertEqual(self.stdin.read_text(), "")

    def test_a_windows_step_sends_its_files_from_the_pis_copy(self):
        """The PC's WSL can be root for any Windows program, so a Windows step's script, files and plan
        go from the Pi's own repo at the card's commit, on stdin."""
        self.commit("hermes/w.ps1", "# pc-steps-needs: hermes/a.sh\nWrite-Output hi\n")
        c = self.commit("scripts/steps/steps.tsv",
                        PC_CATALOG + "pc-win\twindows\t^hermes/w\\.ps1$\t5\thermes/w.ps1 -Quiet\tKeep WSL\tnothing\n")
        self.answer.write_text("running pc-win\nRESULT 0 2\n")
        sent, q = self.run_tap("pc-win@gaming", "pc-win")
        self.assertTrue(sent, q.edits)
        self.assertTrue(sent[0].endswith(f"me@192.0.2.10 run pc-win {c}"), sent[0])
        data = self.stdin.read_text().splitlines()
        self.assertEqual(data[0], "STEP pc-win any")
        self.assertTrue(data[1].startswith("FILE hermes/w.ps1 ") and data[2].startswith("FILE hermes/a.sh "), data)
        self.assertEqual(data[-2:], [f"WINDOWS 5 {c} hermes/w.ps1 -Quiet", "END"])
        self.assertIn("✅ Done", q.edits[-1][0])

    def test_the_other_pc_runs_on_its_own(self):
        self.add_pad()
        sent, q = self.run_tap("pc-wsl@pad")
        self.assertEqual(len(sent), 1)
        self.assertIn(f"-i {self.d}/pc_steps_pad_windows_ed25519 -p 23", sent[0])
        self.assertTrue(sent[0].endswith(f"owner@192.0.2.11 run pc-wsl {self.c1}"), sent[0])
        self.assertIn("pc-wsl@gaming", rs.load_state()["pending"])   # the gaming PC's card still waits

    def test_omarchy_step_runs_on_its_port(self):
        self.up.update({22: False, 2222: True})
        sent, q = self.run_tap("pc-pop@gaming", "pc-pop")
        self.assertEqual(len(sent), 1)
        self.assertIn(f"-i {self.d}/pc_steps_gaming_linux_ed25519 -p 2222 ", sent[0])
        self.assertIn("HostKeyAlias=pcsteps-gaming-linux", sent[0])
        self.assertIn("✅ Done", q.edits[-1][0])

    def test_a_step_for_one_pc_is_refused_on_another(self):
        self.add_pad()
        st = rs.load_state()
        st["pending"]["pc-pop@pad"] = {"commit": self.c1, "ts": 1}
        rs.save_state(st)
        upd, q = self.update("rs:run:pc-pop@pad")
        q.message.text_html = "card"
        asyncio.run(rs.on_callback(upd, SimpleNamespace(bot=FakeBot())))
        self.assertFalse(self.got.exists())
        self.assertIn("no longer in the list", q.edits[-1][0])

    def test_a_card_from_before_per_pc_cards_asks_again(self):
        self.add_pad()
        st = rs.load_state()
        st["pending"]["pc-wsl"] = {"commit": self.c1, "ts": 1}
        rs.save_state(st)
        upd, q = self.update("rs:run:pc-wsl")
        bot = FakeBot()
        asyncio.run(rs.on_callback(upd, SimpleNamespace(bot=bot)))
        self.assertFalse(self.got.exists())
        self.assertIn("once for each PC", q.edits[-1][0])
        self.assertEqual([buttons(m)[0] for _, m in bot.sent], ["rs:run:pc-wsl@gaming", "rs:run:pc-wsl@pad"])
        self.assertEqual(sorted(rs.load_state()["pending"]), ["pc-wsl@gaming", "pc-wsl@pad"])

    def test_wrong_host_key_on_a_shared_port_says_other_os(self):
        bad = self.d / "bad-ssh"
        bad.write_text('#!/bin/sh\necho "Host key verification failed." >&2\nexit 255\n')
        bad.chmod(0o755)
        with mock.patch.object(rs, "PC_SSH", str(bad)):
            out = asyncio.run(rs.ask_pc("gaming", "windows", "check"))
            self.assertIn("isn't the one its setup pinned", out[0])        # different ports: a real mismatch
            self.reg.write_text(f"gaming windows 192.0.2.10 22 me {MAC} -\ngaming linux 192.0.2.10 22 pcsteps {MAC} -\n")
            out = asyncio.run(rs.ask_pc("gaming", "windows", "check"))
        self.assertIn("may be running Omarchy", out[0])
        self.assertIn("/pc", out[0])

    def test_registry_skips_bad_lines(self):
        self.reg.write_text("gaming windows 192.0.2.10 22 -oProxyCommand=x - -\n"
                            "gaming windows -oX 22 me - -\n"
                            "gaming windows 192.0.2.10 ²2 me - -\n"
                            "gaming windows 192.0.2.10 70000 me - -\n"
                            "pad windows 192.0.2.11 23 owner - -\n")
        self.assertEqual(list(rs.pc_registry()), ["pad"])

    def test_pc_refusal_is_shown(self):
        self.answer.write_text("ERR tracked files have local edits on the PC\n")
        _, q = self.run_tap()
        self.assertIn("Not run: tracked files have local edits on the PC", q.edits[-1][0])

    def test_off_pc_is_woken_then_runs(self):
        self.up[22] = False
        calls = {"n": 0}

        def port(h, p, timeout=2.0):
            if p == 22:
                calls["n"] += 1
                return calls["n"] > 2
            return False
        with mock.patch.object(rs, "port_open", port):
            sent, q = self.run_tap()
        self.assertEqual(self.wol, [(bytes.fromhex("aabbccddeeff"), "192.0.2.255")])
        self.assertTrue(any("I woke it" in t for t, _ in q.edits))
        self.assertEqual(len(sent), 1)
        self.assertIn("✅ Done", q.edits[-1][0])

    def test_other_os_running_is_not_switched(self):
        self.up.update({22: False, 2222: True})
        sent, q = self.run_tap()
        self.assertEqual(sent, [])
        self.assertEqual(self.wol, [])
        self.assertIn("running Omarchy", q.edits[-1][0])
        self.up.update({22: True, 2222: False})
        sent, q = self.run_tap("pc-pop@gaming", "pc-pop")
        self.assertEqual(sent, [])
        self.assertIn("running Windows", q.edits[-1][0])

    def test_off_without_wol_address(self):
        self.add_pad()
        self.up[23] = False
        sent, q = self.run_tap("pc-wsl@pad")
        self.assertEqual(sent, [])
        self.assertIn("no Wake-on-LAN address", q.edits[-1][0])

    def test_not_set_up(self):
        os.remove(self.d / "pc_steps_gaming_windows_ed25519")
        self.up[22] = False
        sent, q = self.run_tap()
        self.assertEqual(sent, [])
        self.assertEqual(self.wol, [])          # no wake for a PC that can't run it anyway
        self.assertIn("install-pc-steps.ps1 -Name gaming", q.edits[-1][0])
        os.remove(self.d / "pc_steps_gaming_linux_ed25519")
        sent, q = self.run_tap("pc-pop@gaming", "pc-pop")
        self.assertIn("install-pc-steps.sh --name gaming", q.edits[-1][0])

    def test_ask_again_on_a_card_from_before_any_pc_was_set_up(self):
        """A card made with no PC set up has the key "<id>@": Ask again asks the PCs set up now."""
        upd, q = self.update("rs:ask:pc-wsl@")
        bot = FakeBot()
        asyncio.run(rs.on_callback(upd, SimpleNamespace(bot=bot)))
        self.assertIn("pc-wsl@gaming", rs.load_state()["pending"])
        self.assertNotIn("pc-wsl@", rs.load_state()["pending"])

    def test_manual_step_is_a_card_with_done_and_never_runs(self):
        st = rs.load_state()
        bot = FakeBot()
        asyncio.run(rs._send_card(bot, st, "man-x", rs.head()))
        text, markup = bot.sent[0]
        self.assertIn("A step for you on the gaming PC", text)
        self.assertIn("sudo bash pc/c.sh", text)
        self.assertEqual(buttons(markup), ["rs:ok:man-x"])
        rs.save_state(st)
        upd, q = self.update("rs:run:man-x")
        q.message.text_html = "card"
        asyncio.run(rs.on_callback(upd, SimpleNamespace(bot=FakeBot())))
        self.assertFalse(self.got.exists())

    def test_list_screen_lists_each_pc(self):
        text, rows = asyncio.run(rs._list_screen())
        self.assertIn("the gaming PC: Windows ✅ · Omarchy ✅", text)
        self.assertIn("NpuLaptop: Windows ❌", text)
        menus = [b[1] for r in rows for b in r]
        for g in ("wsl", "linux", "yours"):
            self.assertIn(f"rs:menu:{g}", menus)
        self.assertIn(("1", "rs:ask:pc-wsl@gaming"), asyncio.run(rs._menu_screen("wsl"))[1][0])
        self.assertIn(("1", "rs:ask:pc-pop@gaming"), asyncio.run(rs._menu_screen("linux"))[1][0])
        self.assertIn("rs:ask:man-x", [b[1] for r in asyncio.run(rs._menu_screen("yours"))[1] for b in r])

    def test_how_to_set_a_pc_up_is_in_its_menu_not_on_the_overview(self):
        text, _ = asyncio.run(rs._list_screen())
        self.assertIn("NpuLaptop: Windows ❌ not set up", text)
        self.assertNotIn("install-pc-steps", text)
        menu, _ = asyncio.run(rs._menu_screen("windows"))
        self.assertIn("NpuLaptop isn't set up for steps: <code>pc\\install-pc-steps.ps1 -Name pad</code>", menu)


class FailedRunStaysListed(Base):
    """A Run that failed or couldn't run leaves the step on the /steps overview."""
    def ask(self):
        st = rs.load_state()
        asyncio.run(rs._send_card(FakeBot(), st, "ok-step", rs.head()))
        rs.save_state(st)

    def tap_run(self, answer):
        upd, _q = self.update("rs:run:ok-step")

        async def go():
            async with FakeRunner(self.sock, answer):
                await rs.on_callback(upd, SimpleNamespace(bot=FakeBot()))
                return await rs._list_screen()
        return asyncio.run(go())

    def test_a_failed_run_is_still_waiting(self):
        self.ask()
        text, _rows = self.tap_run(lambda line: ["boom", "RESULT 3 1"])
        self.assertIn("failed last time", text)
        self.assertNotIn("Nothing is waiting for you", text)
        self.assertNotIn("running", rs.load_state()["pending"][next(iter(rs.load_state()["pending"]))])

    def test_a_run_that_did_not_start_is_still_waiting(self):
        self.ask()
        text, _rows = self.tap_run(lambda line: ["ERR tracked files have local edits on the Pi"])
        self.assertIn("didn&#x27;t run last time", text)
        self.assertNotIn("Nothing is waiting for you", text)

    def test_a_run_that_worked_leaves_the_list(self):
        self.ask()
        text, _rows = self.tap_run(lambda line: ["RESULT 0 1"])
        self.assertIn("Nothing is waiting for you", text)


if __name__ == "__main__":
    unittest.main()
