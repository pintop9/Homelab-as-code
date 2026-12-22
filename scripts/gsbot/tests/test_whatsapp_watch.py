"""WhatsApp bot watch: a message for every restart it did by itself, a restart when it freezes or
systemd gives up, never in a loop, and nothing for restarts by hand."""
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

import whatsapp_watch as ww

T0 = 1_000_000.0


def obs(pid=100, start=5_000_000, nrestarts=0, active="active", hb_state="online", hb_age=10,
        hb_pid=None, uptime=3600, now=T0):
    hb = None if hb_state is None else {"pid": hb_pid or pid, "at": (now - hb_age) * 1000, "state": hb_state}
    return {"installed": True, "active": active, "sub": "running", "pid": pid, "start": start,
            "nrestarts": nrestarts, "uptime": uptime, "hb": hb}


def run(state, o, now=T0, **kw):
    kw.setdefault("mode", "on")
    kw.setdefault("frozen", 300)
    kw.setdefault("down_checks", 2)
    kw.setdefault("max_restarts", 3)
    kw.setdefault("cooldown", 6 * 3600)
    return ww.decide(state, o, now, **kw)


def kinds(acts):
    return [a["do"] for a in acts]


class RestartedTests(unittest.TestCase):
    def test_first_look_and_quiet_running_bot_say_nothing(self):
        state = {}
        self.assertEqual(run(state, obs()), [])
        for i in range(5):
            self.assertEqual(run(state, obs(now=T0 + i * 120), T0 + i * 120), [])

    def test_restart_by_itself_is_reported_once(self):
        state = {}
        run(state, obs())
        acts = run(state, obs(pid=200, start=9_000_000, nrestarts=1))
        self.assertEqual(kinds(acts), ["restarted"])
        self.assertEqual((acts[0]["n"], acts[0]["old_pid"]), (1, 100))
        self.assertEqual(run(state, obs(pid=200, start=9_000_000, nrestarts=1)), [])

    def test_crash_loop_is_one_message_with_the_count(self):
        state = {}
        run(state, obs())
        acts = run(state, obs(pid=900, start=9_000_000, nrestarts=5))
        self.assertEqual([(a["do"], a["n"]) for a in acts], [("restarted", 5)])

    def test_restart_by_hand_or_reboot_says_nothing(self):
        state = {}
        run(state, obs(nrestarts=2))
        self.assertEqual(run(state, obs(pid=300, start=9_000_000, nrestarts=2)), [])   # systemctl restart
        self.assertEqual(run(state, obs(pid=50, start=20_000, nrestarts=0)), [])       # reboot

    def test_our_own_restart_is_not_reported(self):
        state = {}
        run(state, obs())
        state["ours"] = True
        self.assertEqual(run(state, obs(pid=200, start=9_000_000, nrestarts=1)), [])

    def test_not_installed_does_nothing(self):
        state = {}
        self.assertEqual(ww.decide(state, {"installed": False}, T0), [])
        self.assertEqual(state, {})


class FrozenTests(unittest.TestCase):
    def test_stale_heartbeat_restarts_it(self):
        state = {}
        run(state, obs())
        acts = run(state, obs(hb_age=400))
        self.assertEqual([(a["do"], a["restart"]) for a in acts], [("frozen", True)])
        self.assertTrue(state["ours"])

    def test_no_heartbeat_yet_is_never_frozen(self):
        """Old bot code (before this change) writes no health.json, or an old process wrote it."""
        state = {}
        self.assertEqual(run(state, obs(hb_state=None)), [])
        self.assertEqual(run(state, obs(hb_age=4000, hb_pid=99)), [])

    def test_just_started_is_not_frozen(self):
        self.assertEqual(run({}, obs(hb_age=400, uptime=200)), [])

    def test_never_a_restart_loop(self):
        state, t, restarts, alerts = {}, T0, 0, 0
        for _ in range(30):
            for a in run(state, obs(hb_age=400), t):
                restarts += a["restart"]
                alerts += not a["restart"]
            state.pop("ours", None)
            t += 120
        self.assertEqual((restarts, alerts), (3, 1))

    def test_alert_mode_never_restarts(self):
        acts = run({}, obs(hb_age=400), mode="alert")
        self.assertEqual([(a["do"], a["restart"]) for a in acts], [("frozen", False)])


class DownTests(unittest.TestCase):
    def test_failed_is_started_again_after_two_looks_then_back(self):
        state = {}
        run(state, obs())
        self.assertEqual(run(state, obs(active="failed", pid=0), T0 + 120), [])
        acts = run(state, obs(active="failed", pid=0), T0 + 240)
        self.assertEqual([(a["do"], a["restart"], a["failed"]) for a in acts], [("down", True, True)])
        self.assertEqual(run(state, obs(active="failed", pid=0), T0 + 360), [])
        state.pop("ours", None)
        self.assertEqual(kinds(run(state, obs(pid=400, start=9_000_000, now=T0 + 480), T0 + 480)), ["up"])

    def test_stopped_by_hand_is_only_a_message(self):
        state = {}
        run(state, obs(active="inactive", pid=0))
        acts = run(state, obs(active="inactive", pid=0))
        self.assertEqual([(a["do"], a["restart"], a["failed"]) for a in acts], [("down", False, False)])

    def test_waiting_to_restart_is_not_down(self):
        state = {}
        for _ in range(3):
            self.assertEqual(run(state, obs(active="activating", pid=0)), [])


class LinkTests(unittest.TestCase):
    def test_qr_waiting_is_said_once_until_linked(self):
        state = {}
        self.assertEqual(kinds(run(state, obs(hb_state="qr"))), ["link"])
        self.assertEqual(run(state, obs(hb_state="qr")), [])
        run(state, obs(hb_state="online"))
        self.assertEqual(kinds(run(state, obs(hb_state="qr"))), ["link"])


class LookTests(unittest.TestCase):
    def test_parse_show(self):
        out = ("LoadState=loaded\nActiveState=active\nSubState=running\nResult=success\nNRestarts=4\n"
               "MainPID=1234\nExecMainStartTimestampMonotonic=98765\n")
        self.assertEqual(ww.parse_show(out), {"installed": True, "active": "active", "sub": "running",
                                              "result": "success", "pid": 1234, "nrestarts": 4, "start": 98765})
        self.assertFalse(ww.parse_show("LoadState=not-found\n")["installed"])

    def test_exit_reason_from_the_bots_own_note(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(ww, "BOT_DIR", d), \
                mock.patch.object(ww, "_run", return_value=(1, "")):
            with open(os.path.join(d, "last-exit.json"), "w") as fh:
                json.dump({"pid": 100, "reason": "WhatsApp not connected for 5 min"}, fh)
            self.assertEqual(ww.exit_reason(100), "WhatsApp not connected for 5 min")
            self.assertEqual(ww.exit_reason(222), "")      # about another process

    def test_exit_reason_from_systemd(self):
        log = "Started x\nA process of this unit has been killed by the OOM killer.\nwhatsapp-bot.service: Failed with result 'oom-kill'."
        with tempfile.TemporaryDirectory() as d, mock.patch.object(ww, "BOT_DIR", d), \
                mock.patch.object(ww, "_run", return_value=(0, log)):
            self.assertIn("out of memory", ww.exit_reason(100))

    def test_restart_without_sudo_ends_the_stuck_process(self):
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        threading.Thread(target=p.wait, daemon=True).start()     # systemd reaps it on the Pi
        try:
            with mock.patch.object(ww, "_run", return_value=(1, "sudo: a password is required")):
                done, how = ww.restart_bot(p.pid)
            self.assertTrue(done, how)
            p.wait(10)
        finally:
            if p.poll() is None:
                p.kill()

    def test_restart_without_sudo_or_process_says_why(self):
        with mock.patch.object(ww, "_run", return_value=(1, "sudo: a password is required")):
            done, how = ww.restart_bot(0)
        self.assertFalse(done)
        self.assertIn("password", how)

    def test_messages_are_short_html(self):
        for text in (ww.restarted_text(1, "WhatsApp disconnected (NAVIGATION) <x>"),
                     ww.frozen_text(400, True), ww.frozen_text(400, False), ww.frozen_text(400, True, False, "no"),
                     ww.down_text(True, True), ww.down_text(True, False), ww.down_text(False, False),
                     ww.UP_TEXT, ww.LINK_TEXT):
            self.assertLess(len(text), 600)
            self.assertNotIn("<x>", text)

    def test_status_text(self):
        o = obs(hb_state="qr", hb_age=20)
        text = ww.status_text(o, {"history": [T0 - 60, T0 - 3 * 86400]}, T0)
        self.assertIn("needs linking", text)
        self.assertIn("1 in 24 h, 2 in 7 days", text)
        self.assertIn("No <code>", ww.status_text({"installed": False}, {}, T0))


if __name__ == "__main__":
    unittest.main()
