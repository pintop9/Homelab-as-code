"""🛟 rescue.py: a crash while the bot starts opens a small stand-in that still answers /fix."""
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from types import SimpleNamespace
from unittest import mock

import rescue

BOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OWNER = 555
ENV = {"TELEGRAM_ALLOWED_USER_ID": str(OWNER), "TELEGRAM_BOT_TOKEN": "123456789:" + "A" * 35}


def boom(msg="could not convert string to float: ''"):
    """An exception raised from a file in the bot's folder, as an import that fails would be."""
    code = compile(f"raise ValueError({msg!r})", os.path.join(BOT, "watchlist.py"), "exec")
    try:
        exec(code, {})
    except ValueError as e:
        return type(e), e, e.__traceback__
    raise AssertionError("no exception")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        p = mock.patch.dict(os.environ, {**ENV, "RESCUE_STATE_FILE": os.path.join(self.tmp, "rescue_state.json")})
        p.start()
        self.addCleanup(p.stop)


class TheError(Base):
    def test_names_the_bot_file_and_line(self):
        err = rescue.describe(*boom())
        self.assertEqual(err["where"], "watchlist.py:1")
        self.assertIn("ValueError", err["what"])
        self.assertIn("Traceback", err["log"])

    def test_the_same_error_with_other_numbers_has_one_key(self):
        a = rescue.describe(*boom("timeout 50 too small for 1 indexer"))
        b = rescue.describe(*boom("timeout 70 too small for 3 indexer"))
        self.assertEqual(a["sig"], b["sig"])

    def test_the_bot_token_never_shows(self):
        err = rescue.describe(*boom(f"bad token {ENV['TELEGRAM_BOT_TOKEN']}"))
        for text in (err["what"], err["log"]):
            self.assertNotIn(ENV["TELEGRAM_BOT_TOKEN"], text)

    def test_a_syntax_error_names_its_own_file(self):
        try:
            compile("def x(:\n", os.path.join(BOT, "menu.py"), "exec")
        except SyntaxError as e:
            err = rescue.describe(type(e), e, e.__traceback__)
        self.assertEqual(err["where"], "menu.py:1")


class When(Base):
    def test_only_a_crash_while_starting(self):
        self.assertTrue(rescue.should_rescue(ValueError, now=rescue._STARTED + 10))
        self.assertFalse(rescue.should_rescue(ValueError, now=rescue._STARTED + 3600))   # ran, then crashed
        with mock.patch.dict(os.environ, {"RESCUE_WINDOW": "7200"}):
            self.assertTrue(rescue.should_rescue(ValueError, now=rescue._STARTED + 3600))

    def test_not_for_ctrl_c_an_exit_or_without_an_owner(self):
        now = rescue._STARTED + 1
        self.assertFalse(rescue.should_rescue(KeyboardInterrupt, now=now))
        self.assertFalse(rescue.should_rescue(SystemExit, now=now))
        with mock.patch.dict(os.environ, {"TELEGRAM_ALLOWED_USER_ID": ""}):
            self.assertFalse(rescue.should_rescue(ValueError, now=now))
        with mock.patch.dict(os.environ, {"RESCUE": "off"}):
            self.assertFalse(rescue.should_rescue(ValueError, now=now))

    def test_told_once_per_error(self):
        err = rescue.describe(*boom())
        self.assertTrue(rescue.worth_telling({}, err))
        told = {"told_sig": err["sig"], "told_at": time.time()}
        self.assertFalse(rescue.worth_telling(told, err))
        self.assertTrue(rescue.worth_telling({**told, "told_at": time.time() - 7 * 3600}, err))
        other = rescue.describe(*boom("another"))
        self.assertTrue(rescue.worth_telling(told, {**other, "sig": "x"}))

    def test_state_says_which_process_is_in_rescue_mode(self):
        err = rescue.describe(*boom())
        rescue.enter(err)
        st = rescue.load_state()
        self.assertTrue(st["active"])
        self.assertEqual(st["pid"], os.getpid())
        self.assertEqual(st["where"], "watchlist.py:1")
        rescue.leave()
        self.assertFalse(rescue.load_state()["active"])


class FakeMessage:
    def __init__(self):
        self.sent = []

    async def reply_text(self, text, **kw):
        self.sent.append((text, kw))


class FakeQuery:
    def __init__(self, data):
        self.data = data
        self.message = FakeMessage()
        self.edits, self.answers = [], []

    async def answer(self, text=None, **kw):
        self.answers.append(text)

    async def edit_message_text(self, text, **kw):
        self.edits.append((text, kw))


def buttons(kw):
    return [b.callback_data for row in kw["reply_markup"].inline_keyboard for b in row]


class Screens(Base):
    def setUp(self):
        super().setUp()
        self.r = rescue.Rescue(rescue.describe(*boom()))
        self.r.app = mock.Mock()
        self.ask = mock.patch.object(rescue, "_rollback_ask", return_value=(True, "⏪ Go back <b>2 commit(s)</b>?"))
        self.ask.start()
        self.addCleanup(self.ask.stop)

    def press(self, data, user=OWNER):
        q = FakeQuery(data)
        asyncio.run(self.r.on_button(SimpleNamespace(callback_query=q, effective_user=SimpleNamespace(id=user)), None))
        return q

    def test_any_message_from_the_owner_shows_the_rescue_screen(self):
        m = FakeMessage()
        upd = SimpleNamespace(effective_user=SimpleNamespace(id=OWNER), effective_message=m)
        asyncio.run(self.r.on_message(upd, None))
        text, kw = m.sent[0]
        self.assertIn("Rescue mode", text)
        self.assertIn("watchlist.py:1", text)
        self.assertEqual(buttons(kw), ["rsq:log", "rsq:restart", "rsq:rb"])

    def test_nobody_else_gets_an_answer(self):
        m = FakeMessage()
        asyncio.run(self.r.on_message(SimpleNamespace(effective_user=SimpleNamespace(id=1), effective_message=m), None))
        self.assertEqual(m.sent, [])
        q = self.press("rsq:restart", user=1)
        self.assertEqual(q.edits, [])
        self.r.app.stop_running.assert_not_called()

    def test_log_shows_the_traceback(self):
        q = self.press("rsq:log")
        self.assertIn("Traceback", q.message.sent[0][0])
        self.assertIn("<pre>", q.message.sent[0][0])

    def test_restart_stops_the_stand_in_to_start_the_real_bot(self):
        self.press("rsq:restart")
        self.r.app.stop_running.assert_called_once()
        self.assertEqual(self.r.then, "restart")

    def test_rollback_asks_then_rolls_back_and_restarts(self):
        q = self.press("rsq:rb")
        self.assertIn("Go back", q.edits[0][0])
        self.assertEqual(buttons(q.edits[0][1]), ["rsq:rby", "rsq:back"])
        self.r.app.stop_running.assert_not_called()
        with mock.patch.object(rescue, "_rollback", return_value=(True, "⏪ Rolled back 2 commit(s).")):
            q = self.press("rsq:rby")
        self.assertIn("Rolled back", q.edits[0][0])
        self.r.app.stop_running.assert_called_once()

    def test_a_rollback_that_fails_stays_in_rescue_mode(self):
        with mock.patch.object(rescue, "_rollback", return_value=(False, "Local code changes block it")):
            q = self.press("rsq:rby")
        self.assertIn("Local code changes", q.edits[0][0])
        self.r.app.stop_running.assert_not_called()

    def test_no_rollback_button_without_an_earlier_update(self):
        _, rows = rescue.screen(self.r.err, can_rollback=False)
        self.assertEqual([d for _, d in rows[0]], ["rsq:log", "rsq:restart"])

    def test_the_owner_is_told_once(self):
        sent = []

        async def send_message(chat, text, **kw):
            sent.append((chat, text))
        bot = SimpleNamespace(send_message=send_message)
        asyncio.run(self.r.tell(bot))
        asyncio.run(self.r.tell(bot))
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][0], OWNER)

    def test_a_message_that_could_not_be_sent_is_tried_next_time(self):
        async def offline(chat, text, **kw):
            raise OSError("offline")
        asyncio.run(self.r.tell(SimpleNamespace(send_message=offline)))
        self.assertTrue(rescue.worth_telling(rescue.load_state(), self.r.err))


class WhenTheBotCantStart(Base):
    """The real path: an uncaught error at the top of a script that called guard()."""
    def test_the_hook_runs_the_stand_in_then_starts_again(self):
        script = textwrap.dedent(f"""
            import os, sys
            sys.path.insert(0, {BOT!r})
            import rescue
            rescue.serve = lambda err: print("SERVE", err["where"]) or "retry"
            os.execv = lambda *a: print("EXEC", flush=True) or os._exit(0)
            rescue.guard()
            exec(compile("float('')", os.path.join({BOT!r}, "watchlist.py"), "exec"))
        """)
        out = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=60,
                             env={**os.environ}, cwd=self.tmp)
        self.assertIn("SERVE watchlist.py:1", out.stdout, out.stderr)
        self.assertIn("EXEC", out.stdout)
        self.assertIn("ValueError", out.stderr)                 # still in the journal
        with open(os.environ["RESCUE_STATE_FILE"]) as fh:
            self.assertFalse(json.load(fh)["active"])           # left again before the new start

    def test_gsbot2_guards_before_loading_its_modules(self):
        with open(os.path.join(BOT, "gsbot2.py"), encoding="utf-8") as fh:
            src = fh.read()
        self.assertLess(src.index("rescue.guard()"), src.index("\nimport features"))
        self.assertLess(src.index("_reload_dotenv()\n"), src.index("rescue.guard()"))


if __name__ == "__main__":
    unittest.main()
