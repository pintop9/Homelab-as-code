"""🧾 Hermes jobs: the job files, long tasks that outlive the stream, and picking up after a restart."""
import asyncio
import os
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import hermes
import hermes_jobs as jobs


class _TmpJobs(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.enterContext(patch.object(jobs, "DIR", self.dir.name))
        self.addCleanup(self.dir.cleanup)


class Store(_TmpJobs):
    def test_lifecycle(self):
        j = jobs.create(42, "plex is slow", {"parts": [{"text": "plex is slow"}]}, "kagent/hermes")
        self.assertEqual(jobs.get(j["id"])["state"], "queued")
        jobs.update(j["id"], state="running", task_id="t1")
        r = jobs.get(j["id"])
        self.assertTrue(r["started"])
        self.assertEqual([x["id"] for x in jobs.active()], [j["id"]])
        jobs.update(j["id"], state="done", result="fixed")
        self.assertTrue(jobs.get(j["id"])["finished"])
        self.assertEqual(jobs.active(), [])
        self.assertIn("done in", jobs.line(jobs.get(j["id"])))

    def test_bad_ids_are_refused(self):
        self.assertIsNone(jobs.get("../../etc/passwd"))
        self.assertIsNone(jobs.update("nope", state="done"))

    def test_prune_keeps_active_jobs(self):
        live = jobs.create(1, "still running", None, "a")
        jobs.update(live["id"], state="running")
        for i in range(5):
            j = jobs.create(1, f"old {i}", None, "a")
            jobs.update(j["id"], state="done")
        jobs.prune(keep=2)
        states = [j["state"] for j in jobs.all_jobs()]
        self.assertEqual(states.count("done"), 2)
        self.assertIn("running", states)
        self.assertFalse([n for n in os.listdir(self.dir.name) if n.endswith(".tmp")])

    def test_canceled_stays_canceled(self):
        j = jobs.create(1, "x", None, "a")
        jobs.update(j["id"], state="canceled")
        tok = hermes._TURN_JOB.set(j["id"])
        try:
            hermes._job_set(state="failed", error="boom")
        finally:
            hermes._TURN_JOB.reset(tok)
        self.assertEqual(jobs.get(j["id"])["state"], "canceled")
        self.assertEqual(jobs.get(j["id"])["error"], "boom")


class ResumePlan(unittest.TestCase):
    def test_decisions(self):
        now = time.time()
        text_msg = {"parts": [{"text": "hi"}], "contextId": "c1"}
        cases = {
            "attach": {"id": "a", "state": "running", "task_id": "t", "updated": now},
            "waiting": {"id": "w", "state": "waiting", "task_id": "t2", "updated": now},
            "requeue": {"id": "q", "state": "queued", "source": "chat", "msg": text_msg, "updated": now},
            "approval": {"id": "p", "state": "queued", "next_msg": {"taskId": "t3", "parts": []},
                         "msg": text_msg, "updated": now},
            "midsend": {"id": "m", "state": "running", "msg": text_msg, "updated": now},
            "alert": {"id": "al", "state": "queued", "source": "alert", "msg": text_msg, "updated": now},
            "old": {"id": "o", "state": "running", "task_id": "t", "updated": now - hermes.RESUME_MAX - 5},
        }
        got = {j["id"]: how for j, how in hermes._resume_plan(list(cases.values()), now)}
        self.assertEqual(got, {"a": "attach", "w": "attach", "q": "requeue", "p": "replay",
                               "m": "drop", "al": "drop", "o": "drop"})


class WaitShowsSteps(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(hermes.time, "sleep"))

    def test_new_history_is_emitted_and_blips_are_survived(self):
        step = {"parts": [{"data": {"name": "ssh_diagnose", "args": {"check": "disk"}}}]}
        replies = [
            {"task": {"id": "t", "status": {"state": "working"}, "history": [{"parts": []}]}},
            hermes.HermesUnavailable("blip"),
            {"task": {"id": "t", "status": {"state": "working"}, "history": [{"parts": []}, step]}},
            {"task": {"id": "t", "status": {"state": "completed"}, "history": [{"parts": []}, step]}},
        ]

        def rpc(*_a, **_k):
            r = replies.pop(0)
            if isinstance(r, Exception):
                raise r
            return r
        seen = []
        with patch.object(hermes, "_rpc", side_effect=rpc):
            task = hermes._wait({"id": "t", "status": {"state": "working"}}, 600,
                                lambda k, m: seen.append(m))
        self.assertEqual(hermes._state(task), "completed")
        self.assertEqual(seen, [step])            # the first poll's history was already shown


class _Msg:
    message_id = 7

    def __init__(self):
        self.edit_text = AsyncMock()
        self.reply_text = AsyncMock(return_value=SimpleNamespace(delete=AsyncMock()))


class Heartbeat(_TmpJobs, unittest.IsolatedAsyncioTestCase):
    async def test_box_appears_while_thinking_and_records_task(self):
        bot = SimpleNamespace(send_message=AsyncMock(return_value=_Msg()))
        j = jobs.create(1, "long one", None, "kagent/hermes")
        p = hermes._Progress(bot, 1, j["id"])
        p.on_event("statusUpdate", {"taskId": "t9", "contextId": "c9", "status": {}})
        await p.flush()
        bot.send_message.assert_not_called()      # a quick answer gets no box
        self.assertEqual(jobs.get(j["id"])["task_id"], "t9")   # but the task id is saved at once
        p.t0 -= hermes.HEARTBEAT + 1
        await p.flush()
        bot.send_message.assert_called_once()
        self.assertIn("thinking", bot.send_message.call_args.args[1])
        self.assertIn(f"#{j['id']}", bot.send_message.call_args.args[1])
        self.assertEqual(jobs.get(j["id"])["progress_msg"], 7)

    async def test_still_working_ping(self):
        bot = SimpleNamespace(send_message=AsyncMock(return_value=_Msg()))
        p = hermes._Progress(bot, 1, None)
        p.t0 -= hermes.PING_EVERY + 1
        await p.flush()
        p.msg.reply_text.assert_awaited_once()
        self.assertIn("still on it", p.msg.reply_text.call_args.args[0])


class LongTask(_TmpJobs, unittest.IsolatedAsyncioTestCase):
    async def test_task_still_working_after_stream_is_watched_to_the_end(self):
        j = jobs.create(42, "rebuild the index", None, "kagent/hermes")
        working = {"id": "t1", "contextId": "c1", "status": {"state": "working"}}
        done = {"id": "t1", "contextId": "c1", "status": {"state": "completed"}}

        async def inline(fn, *a):
            return fn(*a)
        bot = SimpleNamespace(send_message=AsyncMock(), send_chat_action=AsyncMock())
        with patch.object(hermes.asyncio, "to_thread", side_effect=inline), \
                patch.object(hermes, "_turn", return_value=working), \
                patch.object(hermes, "_wait", return_value=done) as wait, \
                patch.object(hermes, "_after_tools", new_callable=AsyncMock), \
                patch.object(hermes, "_handle", new_callable=AsyncMock) as handle:
            ok = await hermes._run(bot, SimpleNamespace(), 42, {}, {"parts": []}, job=j["id"])
        self.assertTrue(ok)
        self.assertGreaterEqual(wait.call_args.args[1], hermes.TIMEOUT)    # the long budget
        handle.assert_awaited_once()
        self.assertEqual(handle.call_args.args[4], done)
        self.assertEqual(jobs.get(j["id"])["state"], "running")   # _handle (mocked) sets done/waiting


class Budgets(_TmpJobs, unittest.IsolatedAsyncioTestCase):
    async def _run(self, job=None, timeout=None, waited=None):
        working = {"id": "t1", "contextId": "c1", "status": {"state": "working"}}

        async def inline(fn, *a):
            return fn(*a)
        bot = SimpleNamespace(send_message=AsyncMock(), send_chat_action=AsyncMock())
        clock = iter([1000.0, 1000.0] + [1000.0 + (waited or 0)] * 50)   # _Progress, t0, then later
        with patch.object(hermes.asyncio, "to_thread", side_effect=inline), \
                patch.object(hermes, "_turn", return_value=working), \
                patch.object(hermes, "_wait", return_value=dict(working, status={"state": "completed"})) as wait, \
                patch.object(hermes, "_after_tools", new_callable=AsyncMock), \
                patch.object(hermes, "_handle", new_callable=AsyncMock), \
                patch.object(hermes.time, "time", side_effect=lambda: next(clock)):
            ok = await hermes._run(bot, SimpleNamespace(), 42, {}, {"parts": []}, job=job,
                                   timeout=timeout, quiet=True)
        return ok, wait

    async def test_alert_timeout_is_a_hard_limit(self):
        ok, wait = await self._run(timeout=180, waited=200)
        self.assertFalse(ok)                 # the plain alert goes out, no extra minute
        wait.assert_not_called()

    async def test_restart_does_not_reset_the_job_budget(self):
        j = jobs.create(42, "x", None, "a")
        jobs.update(j["id"], state="running", started=1000.0 - (hermes.JOB_MAX - 300))
        ok, wait = await self._run(job=j["id"])
        self.assertTrue(ok)
        self.assertLessEqual(wait.call_args.args[1], 300)


class Handoff(unittest.TestCase):
    def test_send_does_not_block(self):
        with patch.object(hermes, "_rpc", return_value={"task": {"id": "t"}}) as rpc:
            hermes._send({"parts": []}, 5)
        self.assertEqual(rpc.call_args.args[1]["configuration"], {"blocking": False})


class Resume(_TmpJobs, unittest.IsolatedAsyncioTestCase):
    async def test_restart_attaches_and_requeues(self):
        a = jobs.create(42, "a", {"parts": [{"text": "a"}]}, "kagent/hermes")
        jobs.update(a["id"], state="running", task_id="t1")
        q = jobs.create(42, "b", {"parts": [{"text": "b"}], "contextId": "c"}, "kagent/hermes")
        x = jobs.create(42, "c", {"parts": [{"text": "c"}]}, "kagent/hermes", source="alert")
        bot = SimpleNamespace(send_message=AsyncMock())
        app = SimpleNamespace(bot=bot, chat_data={42: {}}, create_task=Mock(side_effect=lambda c: c.close()))

        async def inline(fn, *a):
            return fn(*a)
        with patch.multiple(hermes, URL="http://h", OWNER_ID=42), \
                patch.object(hermes.asyncio, "to_thread", side_effect=inline), \
                patch.object(hermes, "_queued", new=Mock(side_effect=lambda *a, **k: asyncio.sleep(0))) as queued:
            await hermes.resume_jobs(app)
        calls = {c.kwargs["job"]: c for c in queued.call_args_list}
        self.assertEqual(calls[a["id"]].kwargs["attach"], "t1")
        self.assertNotIn("attach", calls[q["id"]].kwargs)
        self.assertEqual(jobs.get(x["id"])["state"], "interrupted")
        self.assertIn("Retry", bot.send_message.call_args.args[1])


class StopAndNote(_TmpJobs, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(hermes._stops.clear)
        self.addCleanup(hermes._notes.clear)

    def _bot(self):
        return SimpleNamespace(send_message=AsyncMock(return_value=_Msg()), send_chat_action=AsyncMock())

    async def _inline(self, fn, *a):
        return fn(*a)

    def test_wait_raises_when_stopped(self):
        hermes._stops["j1"] = "cancel"
        tok = hermes._TURN_JOB.set("j1")
        try:
            with patch.object(hermes.time, "sleep"), self.assertRaises(hermes.Interrupted):
                hermes._wait({"id": "t", "status": {"state": "working"}}, 600)
        finally:
            hermes._TURN_JOB.reset(tok)

    async def test_note_stops_the_turn_and_starts_again_with_it(self):
        j = jobs.create(42, "why is plex slow", None, "kagent/hermes")
        jobs.update(j["id"], ctx="c1")
        done = {"id": "t2", "contextId": "c1", "status": {"state": "completed"}}
        sent = []

        def turn(msg, timeout, emit):
            sent.append(msg)
            if len(sent) == 1:              # The owner adds a note while Hermes is thinking
                hermes._notes[j["id"]] = ["check the HDD first"]
                hermes._stops[j["id"]] = "note"
                hermes._check_stop()
            return done
        with patch.object(hermes.asyncio, "to_thread", side_effect=self._inline), \
                patch.object(hermes, "_turn", side_effect=turn), \
                patch.object(hermes, "_after_tools", new_callable=AsyncMock), \
                patch.object(hermes, "_handle", new_callable=AsyncMock) as handle:
            ok = await hermes._run(self._bot(), SimpleNamespace(), 42, {}, {"parts": []}, job=j["id"])
        self.assertTrue(ok)
        self.assertEqual(len(sent), 2)
        text = sent[1]["parts"][0]["text"]
        self.assertIn("stopped you to add a note", text)
        self.assertIn("check the HDD first", text)
        self.assertIn("why is plex slow", text)
        self.assertEqual(sent[1]["contextId"], "c1")
        handle.assert_awaited_once()            # only the turn with the note answers
        self.assertEqual(hermes._stops, {})
        self.assertEqual(hermes._notes, {})

    async def test_stop_ends_a_running_job(self):
        j = jobs.create(42, "long scan", None, "kagent/hermes")
        jobs.update(j["id"], state="running", task_id="t1")
        with patch.object(hermes, "_cancel_task", return_value=True) as cancel, \
                patch.object(hermes.asyncio, "to_thread", side_effect=self._inline):
            note = await hermes.cancel_job(j["id"])
        self.assertIn("Stopped", note)
        cancel.assert_called_once_with("t1", "kagent/hermes")
        self.assertEqual(jobs.get(j["id"])["state"], "canceled")
        self.assertEqual(hermes._stops[j["id"]], "cancel")

        def turn(msg, timeout, emit):
            hermes._check_stop()
        with patch.object(hermes.asyncio, "to_thread", side_effect=self._inline), \
                patch.object(hermes, "_turn", side_effect=turn), \
                patch.object(hermes, "_handle", new_callable=AsyncMock) as handle:
            ok = await hermes._run(self._bot(), SimpleNamespace(), 42, {}, {"parts": []}, job=j["id"])
        self.assertTrue(ok)
        handle.assert_not_called()
        self.assertEqual(jobs.get(j["id"])["state"], "canceled")
        self.assertEqual(hermes._stops, {})

    async def test_note_on_running_job_cancels_its_task(self):
        j = jobs.create(42, "x", None, "kagent/hermes")
        jobs.update(j["id"], state="running", task_id="t1")
        with patch.object(hermes, "_cancel_task", return_value=True) as cancel, \
                patch.object(hermes.asyncio, "to_thread", side_effect=self._inline):
            out = await hermes.add_note(SimpleNamespace(bot_data={}), j["id"], "use disk2")
        self.assertIn("starts again", out)
        cancel.assert_called_once()
        self.assertEqual(hermes._stops[j["id"]], "note")
        self.assertEqual(hermes._notes[j["id"]], ["use disk2"])
        self.assertEqual(jobs.get(j["id"])["notes"], ["use disk2"])

    async def test_note_on_queued_job_waits_for_the_start(self):
        j = jobs.create(42, "x", None, "kagent/hermes")
        out = await hermes.add_note(SimpleNamespace(bot_data={}), j["id"], "only look at sonarr")
        self.assertIn("when the job starts", out)
        self.assertNotIn(j["id"], hermes._stops)
        self.assertEqual(hermes._notes[j["id"]], ["only look at sonarr"])
        self.assertEqual(jobs.get(j["id"])["pending_notes"], ["only look at sonarr"])   # survives a restart

    async def test_note_on_waiting_job_drops_the_approval_and_goes_on(self):
        j = jobs.create(42, "fix sonarr", None, "kagent/hermes")
        jobs.update(j["id"], state="waiting", task_id="t1", ctx="c1")
        app = SimpleNamespace(bot=self._bot(), chat_data={42: {}},
                              bot_data={"hermes_pending": {"k": {"task_id": "t1"}, "o": {"task_id": "t9"}}},
                              create_task=Mock(side_effect=lambda c: c.close()))
        with patch.object(hermes, "_cancel_task", return_value=True) as cancel, \
                patch.object(hermes.asyncio, "to_thread", side_effect=self._inline), \
                patch.object(hermes, "OWNER_ID", 42), \
                patch.object(hermes, "_queued", new=Mock(side_effect=lambda *a, **k: asyncio.sleep(0))) as queued:
            out = await hermes.add_note(app, j["id"], "restart radarr instead")
        self.assertIn("dropped", out)
        cancel.assert_called_once()
        self.assertEqual(list(app.bot_data["hermes_pending"]), ["o"])
        msg = queued.call_args.args[4]
        self.assertIn("restart radarr instead", msg["parts"][0]["text"])
        self.assertEqual(msg["contextId"], "c1")
        self.assertNotIn("taskId", msg)
        self.assertEqual(queued.call_args.kwargs["job"], j["id"])
        saved = jobs.get(j["id"])        # a restart before it starts sends the note, not the old task
        self.assertEqual(saved["state"], "queued")
        self.assertIsNone(saved["task_id"])
        self.assertEqual(saved["msg"], msg)

    async def test_box_has_stop_and_note_buttons_until_it_ends(self):
        bot = self._bot()
        j = jobs.create(1, "x", None, "kagent/hermes")
        p = hermes._Progress(bot, 1, j["id"])
        p.t0 -= hermes.HEARTBEAT + 1
        await p.flush()
        kb = bot.send_message.call_args.kwargs["reply_markup"]
        datas = [b.callback_data for b in kb.inline_keyboard[0]]
        self.assertEqual(datas, [f"hm:j:x{j['id']}", f"hm:j:n{j['id']}"])
        self.assertEqual(hermes._job_by_box(1, 7), j["id"])
        p.stopped = "cancel"
        await p.flush(final=True)
        self.assertIsNone(p.msg.edit_text.call_args.kwargs["reply_markup"])
        self.assertIn("You stopped", p.msg.edit_text.call_args.args[0])

    def test_stop_picks_the_running_job(self):
        a = jobs.create(42, "a", None, "x")
        b = jobs.create(42, "b", None, "x")
        jobs.update(a["id"], state="running")
        self.assertEqual(hermes._job_to_act_on(42), a["id"])
        self.assertEqual(hermes._job_to_act_on(42, "#" + b["id"]), b["id"])
        self.assertIsNone(hermes._job_to_act_on(7))


if __name__ == "__main__":
    unittest.main()
