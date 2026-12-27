"""🧯 Daily check of the backup Hermes (backup_check.py): off without HERMES_BACKUP_URL, runs once a
day after the check time, a pass is silent, a failure messages only after the last try of the day,
and the reply must be a disk_usage tool call within the time limit."""
import asyncio
import io
import json
import os
import socket
import tempfile
import unittest
import urllib.error
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import backup_check as bc


def reply(tool_calls=None, content=None):
    msg = {"role": "assistant", "content": content}
    if tool_calls is not None:
        msg["tool_calls"] = tool_calls
    return {"choices": [{"message": msg}]}


def call(name="disk_usage", args='{"path": "/storage"}'):
    return {"id": "c1", "type": "function", "function": {"name": name, "arguments": args}}


class FakeResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def opener_returning(obj, seen=None):
    def _open(req, timeout=None):
        if seen is not None:
            seen.append((req, timeout))
        return FakeResp(json.dumps(obj).encode())
    return _open


def opener_raising(exc):
    def _open(req, timeout=None):
        raise exc
    return _open


class Settings(unittest.TestCase):
    def test_off_without_url(self):
        with patch.dict(os.environ, {"HERMES_BACKUP_URL": ""}):
            self.assertFalse(bc.enabled())

    def test_url_and_copied_comment(self):
        with patch.dict(os.environ, {"HERMES_BACKUP_URL": "http://10.0.0.5:8765/v3/",
                                     "HERMES_BACKUP_MODEL": "phi4       # model name"}):
            self.assertTrue(bc.enabled())
            self.assertEqual(bc.url(), "http://10.0.0.5:8765/v3")
            self.assertEqual(bc.model(), "phi4")

    def test_check_at(self):
        for raw, want in [("07:30", (7, 30)), ("", (8, 0)), ("25:00", (8, 0)), ("x", (8, 0))]:
            with patch.dict(os.environ, {"HERMES_BACKUP_CHECK_AT": raw}):
                self.assertEqual(bc.check_at(), want)

    def test_register_off_adds_no_job(self):
        app = MagicMock()
        with patch.dict(os.environ, {"HERMES_BACKUP_URL": ""}):
            bc.register(app)
        app.job_queue.run_repeating.assert_not_called()

    def test_register_on_adds_job(self):
        app = MagicMock()
        with patch.dict(os.environ, {"HERMES_BACKUP_URL": "http://x:1/v3", "TELEGRAM_ALLOWED_USER_ID": "7"}):
            bc.register(app)
        app.job_queue.run_repeating.assert_called_once()


class Schedule(unittest.TestCase):
    AT = (8, 0)

    def test_not_before_check_time(self):
        self.assertFalse(bc.due({}, datetime(2026, 12, 17, 7, 59), self.AT, 2))

    def test_after_check_time_once(self):
        st, now = {}, datetime(2026, 12, 17, 8, 5)
        self.assertTrue(bc.due(st, now, self.AT, 2))
        self.assertFalse(bc.record(st, now, True, "ok", 5, 2))     # pass: no message
        self.assertFalse(bc.due(st, datetime(2026, 12, 17, 20, 0), self.AT, 2))
        self.assertTrue(bc.due(st, datetime(2026, 12, 18, 8, 0), self.AT, 2))

    def test_message_only_after_last_try(self):
        st, now = {}, datetime(2026, 12, 17, 8, 0)
        self.assertFalse(bc.record(st, now, False, "no reply", 120, 2))   # first fail: try again
        self.assertTrue(bc.due(st, datetime(2026, 12, 17, 8, 10), self.AT, 2))
        self.assertTrue(bc.record(st, datetime(2026, 12, 17, 8, 10), False, "no reply", 120, 2))
        self.assertFalse(bc.due(st, datetime(2026, 12, 17, 8, 20), self.AT, 2))  # quiet till tomorrow

    def test_second_try_passes(self):
        st = {}
        bc.record(st, datetime(2026, 12, 17, 8, 0), False, "no reply", 1, 2)
        self.assertFalse(bc.record(st, datetime(2026, 12, 17, 8, 10), True, "ok", 1, 2))
        self.assertTrue(st["done"])

    def test_new_day_resets_tries(self):
        st = {}
        bc.record(st, datetime(2026, 12, 17, 8, 0), False, "x", 1, 1)
        self.assertFalse(bc.record(st, datetime(2026, 12, 18, 8, 0), True, "ok", 1, 1))
        self.assertEqual(st["tries"], 1)


    def test_retry_after_midnight_finishes_the_run(self):
        at = (23, 55)          # first try 23:55, retry 00:05: the next day by the clock
        st = {}
        self.assertTrue(bc.due(st, datetime(2026, 12, 17, 23, 55), at, 2))
        self.assertFalse(bc.record(st, datetime(2026, 12, 17, 23, 55), False, "no reply", 1, 2))
        self.assertTrue(bc.due(st, datetime(2026, 12, 18, 0, 5), at, 2))      # same run goes on
        self.assertTrue(bc.record(st, datetime(2026, 12, 18, 0, 5), False, "no reply", 1, 2))  # message
        self.assertEqual(st["day"], "2026-12-17")
        self.assertFalse(bc.due(st, datetime(2026, 12, 18, 0, 15), at, 2))
        self.assertTrue(bc.due(st, datetime(2026, 12, 18, 23, 55), at, 2))    # that day's own check

    def test_old_unfinished_run_is_not_carried_on(self):
        st = {}
        bc.record(st, datetime(2026, 12, 17, 8, 0), False, "no reply", 1, 2)   # bot stopped after this
        self.assertFalse(bc.due(st, datetime(2026, 12, 18, 7, 0), self.AT, 2))
        self.assertTrue(bc.due(st, datetime(2026, 12, 18, 8, 0), self.AT, 2))
        self.assertFalse(bc.record(st, datetime(2026, 12, 18, 8, 0), False, "no reply", 1, 2))
        self.assertEqual((st["day"], st["tries"]), ("2026-12-18", 1))


class StatusLine(unittest.TestCase):
    def test_off(self):
        with patch.dict(os.environ, {"HERMES_BACKUP_URL": ""}):
            self.assertIn("daily check off", bc.status_line({}))

    def test_results(self):
        ts = datetime(2026, 12, 17, 8, 0).timestamp()
        with patch.dict(os.environ, {"HERMES_BACKUP_URL": "http://pc:1/v3", "HERMES_BACKUP_CHECK_AT": "07:30"}):
            self.assertIn("not checked yet (daily at 07:30)", bc.status_line({}))
            self.assertIn("passed its check 17 Dec 08:00 (6 s)",
                          bc.status_line({"last": {"ts": ts, "ok": True, "reason": "tool call ok", "seconds": 6.2}}))
            self.assertIn("failed its check 17 Dec 08:00: no reply within 120 s",
                          bc.status_line({"last": {"ts": ts, "ok": False, "reason": "no reply within 120 s"}}))


class Evaluate(unittest.TestCase):
    def test_tool_call_passes(self):
        self.assertEqual(bc.evaluate(reply([call()])), (True, "tool call ok"))

    def test_arguments_as_dict_pass(self):
        self.assertTrue(bc.evaluate(reply([call(args={"path": "/storage"})]))[0])

    def test_words_instead_of_tool(self):
        ok, why = bc.evaluate(reply(content="The disk is 40% full."))
        self.assertFalse(ok)
        self.assertIn("words", why)

    def test_wrong_tool(self):
        ok, why = bc.evaluate(reply([call(name="restart")]))
        self.assertFalse(ok)
        self.assertIn("restart", why)

    def test_broken_arguments(self):
        self.assertFalse(bc.evaluate(reply([call(args="{path: /storage")]))[0])
        self.assertFalse(bc.evaluate(reply([call(args="[1]")]))[0])

    def test_empty_reply(self):
        self.assertFalse(bc.evaluate({})[0])
        self.assertFalse(bc.evaluate({"choices": []})[0])


class RunCheck(unittest.TestCase):
    def test_request_shape(self):
        seen = []
        ok, why, _ = bc.run_check("http://pc:8765/v3", "phi4", 60, opener_returning(reply([call()]), seen))
        self.assertTrue(ok, why)
        req, timeout = seen[0]
        self.assertEqual(req.full_url, "http://pc:8765/v3/chat/completions")
        self.assertEqual(timeout, 60)
        body = json.loads(req.data)
        self.assertEqual(body["model"], "phi4")
        self.assertEqual(body["tools"][0]["function"]["name"], "disk_usage")

    def test_no_url(self):
        self.assertFalse(bc.run_check("", "phi4", 60)[0])

    def test_refused(self):
        ok, why, _ = bc.run_check("http://pc:1/v3", "phi4", 60,
                                  opener_raising(urllib.error.URLError(ConnectionRefusedError("refused"))))
        self.assertFalse(ok)
        self.assertIn("didn't answer", why)

    def test_timeout(self):
        for exc in (socket.timeout("timed out"), urllib.error.URLError(socket.timeout("timed out"))):
            ok, why, _ = bc.run_check("http://pc:1/v3", "phi4", 60, opener_raising(exc))
            self.assertFalse(ok)
            self.assertIn("no reply within 60 s", why)

    def test_http_error(self):
        err = urllib.error.HTTPError("http://pc", 500, "boom", {}, None)
        ok, why, _ = bc.run_check("http://pc:1/v3", "phi4", 60, opener_raising(err))
        self.assertFalse(ok)
        self.assertIn("500", why)

    def test_not_json(self):
        def _open(req, timeout=None):
            return FakeResp(b"<html>")
        self.assertFalse(bc.run_check("http://pc:1/v3", "phi4", 60, _open)[0])

    def test_too_slow_counts_as_fail(self):
        with patch.object(bc.time, "monotonic", side_effect=[0.0, 200.0]):
            ok, why, _ = bc.run_check("http://pc:1/v3", "phi4", 60, opener_returning(reply([call()])))
        self.assertFalse(ok)
        self.assertIn("200 s", why)


class Job(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.p = patch.object(bc, "STATE_FILE", os.path.join(self.tmp, "backup_check_state.json"))
        self.p.start()
        self.env = patch.dict(os.environ, {"HERMES_BACKUP_URL": "http://pc:1/v3", "TELEGRAM_ALLOWED_USER_ID": "7",
                                           "HERMES_BACKUP_TRIES": "1", "HERMES_BACKUP_CHECK_AT": "00:00"})
        self.env.start()
        self.ctx = MagicMock()
        self.ctx.bot.send_message = AsyncMock()

    def tearDown(self):
        self.p.stop()
        self.env.stop()

    def run_job(self, result):
        with patch.object(bc, "run_check", return_value=result), patch("alert_log.note"):
            asyncio.run(bc.backup_check_job(self.ctx))

    def test_pass_is_silent(self):
        self.run_job((True, "tool call ok", 4.0))
        self.ctx.bot.send_message.assert_not_called()
        self.assertTrue(bc.load_state()["done"])

    def test_fail_messages_owner_once(self):
        self.run_job((False, "no reply within 120 s", 120.0))
        self.ctx.bot.send_message.assert_awaited_once()
        args = self.ctx.bot.send_message.await_args
        self.assertEqual(args.args[0], 7)
        self.assertIn("no reply within 120 s", args.args[1])
        self.run_job((False, "no reply within 120 s", 120.0))   # same day: no second message
        self.ctx.bot.send_message.assert_awaited_once()

    def test_unsent_failure_goes_out_later(self):
        from telegram.error import NetworkError
        self.ctx.bot.send_message = AsyncMock(side_effect=NetworkError("down"))
        self.run_job((False, "it didn't answer", 1.0))
        self.assertIn("unsent", bc.load_state())
        self.ctx.bot.send_message = AsyncMock()
        self.run_job((True, "ok", 1.0))
        self.ctx.bot.send_message.assert_awaited_once()
        self.assertNotIn("unsent", bc.load_state())


if __name__ == "__main__":
    unittest.main()
