"""/uplink: incidents from the monitor's states, the report, self-healing and the heartbeat."""
import asyncio
import contextlib
import io
import json
import os
import tempfile
import unittest
from unittest import mock

import uplink


def st(state="ok", since=0.0, **kw):
    """One answer of the uplink monitor."""
    d = {"state": state, "since": since, "fresh": True, "router": {"host": "192.0.2.1", "ok": True, "seconds": 0.001},
         "targets": [{"target": "1.1.1.1:443", "ok": True, "seconds": 0.005}], "dns": {"ok": True, "seconds": 0.05},
         "tunnel": 4, "public": {"ok": True, "seconds": 0.2, "status": 200}, "retrans_ratio": 0.0001,
         "success_ratio": 1.0}
    d.update(kw)
    return d


def run(mem, states, start=1000.0, interval=60):
    """Feed states one check apart; returns every event."""
    events = []
    for i, s in enumerate(states):
        events += uplink.step(mem, s, start + i * interval, interval)
    return events


class Incidents(unittest.TestCase):
    def test_a_blip_is_not_an_incident(self):
        mem = uplink.new_memory()
        self.assertEqual(run(mem, [st(), st("degraded"), st("degraded"), st(), st()]), [])
        self.assertIsNone(mem["open"])
        self.assertEqual(mem["incidents"], [])

    def test_opens_after_three_bad_checks_and_closes_after_two_good(self):
        mem = uplink.new_memory()
        events = run(mem, [st(), st("degraded"), st("degraded"), st("degraded")])
        self.assertEqual([e[0] for e in events], ["opened"])
        self.assertEqual(mem["open"]["start"], 1060.0)            # when it first went bad, not when it was noticed
        events = run(mem, [st(), st("degraded"), st(), st()], start=1240.0)
        self.assertEqual([e[0] for e in events], ["closed"])      # one good check alone doesn't close it
        inc = mem["incidents"][-1]
        self.assertEqual((inc["start"], inc["end"]), (1060.0, 1360.0))
        self.assertIsNone(mem["open"])

    def test_keeps_the_worst_state_and_the_numbers(self):
        mem = uplink.new_memory()
        run(mem, [st("degraded", retrans_ratio=0.12), st("degraded", retrans_ratio=0.39, success_ratio=0.6),
                  st("tunnel", tunnel=0), st("internet", tunnel=0, success_ratio=0.0), st("degraded"), st(), st()])
        inc = mem["incidents"][-1]
        self.assertEqual(inc["worst"], "internet")
        self.assertAlmostEqual(inc["max_loss"], 0.39)
        self.assertEqual(inc["min_answered"], 0.0)
        self.assertEqual(inc["tunnel_down"], 120)
        self.assertEqual(set(inc["states"]), {"degraded", "tunnel", "internet"})
        self.assertEqual(inc["states"], {"degraded": 180, "tunnel": 60, "internet": 60})   # the first two checks count too

    def test_a_monitor_that_does_not_answer_changes_nothing(self):
        mem = uplink.new_memory()
        run(mem, [st("degraded"), st("degraded"), None, None, st("degraded")])
        self.assertIsNotNone(mem["open"])                         # the gap neither reset nor closed it
        run(mem, [None, None, None], start=2000.0)
        self.assertIsNotNone(mem["open"])

    def test_only_the_last_fifty_are_kept(self):
        mem = uplink.new_memory()
        for i in range(uplink.KEEP_INCIDENTS + 5):
            run(mem, [st("dns"), st("dns"), st("dns"), st(), st()], start=10_000.0 * (i + 1))
        self.assertEqual(len(mem["incidents"]), uplink.KEEP_INCIDENTS)

    def test_memory_survives_a_restart(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {"UPLINK_STATE_FILE": os.path.join(tmp, "uplink_state.json")}):
            mem = uplink.new_memory()
            run(mem, [st("router"), st("router"), st("router")])
            mem["pending"].append("a report")
            uplink.save_memory(mem)
            again = uplink.load_memory()
            self.assertEqual(again["open"]["worst"], "router")
            self.assertEqual(again["pending"], ["a report"])
            self.assertEqual(again["bad"], 0)                     # counters start over, the incident doesn't
            with open(os.path.join(tmp, "uplink_state.json"), "w") as fh:
                fh.write("{not json")
            self.assertEqual(uplink.load_memory()["incidents"], [])


class ClockSetRight(unittest.TestCase):
    """After a power cut NTP moves the time of day while an incident may be open."""
    def test_an_incident_keeps_its_real_length_when_the_clock_is_set(self):
        mem, up, now = uplink.new_memory(), 100.0, 1_000_000.0
        events = []
        for i, state in enumerate(["internet"] * 3 + ["ok"] * 2):
            if i == 3:
                now += 300                       # NTP: +5 min between two checks
            uplink.follow_clock(mem, now, up)
            events += uplink.step(mem, st(state), now)
            up += 60
            now += 60
        closed = [inc for what, inc in events if what == "closed"]
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0]["end"] - closed[0]["start"], 180)    # 3 bad checks, a minute apart

    def test_times_from_before_this_run_are_not_moved(self):
        mem = uplink.new_memory()
        mem["open"] = {"start": 500.0, "end": None, "worst": "internet", "states": {}}
        mem["healed_at"] = 400.0
        uplink.follow_clock(mem, 10_000.0, 50.0)
        uplink.follow_clock(mem, 20_000.0, 110.0)      # the clock jumps 9940 s
        self.assertEqual(mem["open"]["start"], 500.0)
        self.assertEqual(mem["healed_at"], 400.0)
        self.assertNotIn("clock_off", json.loads(uplink.dump_memory(mem)))


class Healing(unittest.TestCase):
    UP = 50_000.0       # the Pi has been on for hours

    def setUp(self):
        uplink._tunnel_down_at = None
        self.addCleanup(setattr, uplink, "_tunnel_down_at", None)

    def heal(self, state="tunnel", down=400.0, up=UP, mem=None):
        return uplink.should_heal(mem or uplink.new_memory(), st(state, since=0, tunnel=0), 10_000.0, down, up)

    def test_only_a_tunnel_that_stays_down_while_the_internet_works(self):
        self.assertTrue(self.heal())
        self.assertFalse(self.heal(down=60))                                      # not long enough
        for state in ("internet", "router", "dns", "degraded", "public", "ok"):   # not the tunnel's fault
            self.assertFalse(self.heal(state, down=4000), state)
        self.assertFalse(uplink.should_heal(uplink.new_memory(), None, 10_000.0, 4000, self.UP))

    def test_not_while_the_line_itself_is_bad(self):
        mem = uplink.new_memory()
        lossy = st("tunnel", since=0, tunnel=0, retrans_ratio=0.3)
        failing = st("tunnel", since=0, tunnel=0, success_ratio=0.34)
        for s_ in (lossy, failing):
            self.assertFalse(uplink.should_heal(mem, s_, 10_000.0, 400.0, self.UP))
        self.assertTrue(uplink.should_heal(mem, st("tunnel", since=0, tunnel=0, retrans_ratio=None,
                                                   success_ratio=None), 10_000.0, 400.0, self.UP))

    def test_at_most_once_per_quiet_period(self):
        mem = uplink.new_memory()
        mem["healed_at"] = 10_000.0 - 600
        self.assertFalse(self.heal(mem=mem))
        mem["healed_at"] = 10_000.0 - uplink.HEAL_QUIET - 1
        self.assertTrue(self.heal(mem=mem))

    def test_switched_off(self):
        with mock.patch.object(uplink, "HEAL", False):
            self.assertFalse(self.heal())

    def test_left_alone_while_the_pi_starts(self):
        self.assertFalse(self.heal(up=uplink.BOOT_QUIET - 1))
        self.assertTrue(self.heal(up=uplink.BOOT_QUIET))

    def test_time_down_is_what_the_checks_saw(self):
        down, up = st("tunnel", since=0, tunnel=0), st("ok", since=0)
        self.assertEqual(uplink.seen_down(None, 900), 0)
        self.assertEqual(uplink.seen_down(down, 1000), 0)
        self.assertEqual(uplink.seen_down(None, 1060), 60)          # the monitor didn't answer once
        self.assertEqual(uplink.seen_down(down, 1300), 300)
        self.assertEqual(uplink.seen_down(up, 1360), 0)
        self.assertEqual(uplink.seen_down(down, 1420), 0)           # a new outage counts from its own start

    def test_a_clock_that_jumps_restarts_nothing(self):
        """2026-12-25, after a power cut: the clock jumped 5 minutes ahead and a tunnel that had been
        down for a moment was restarted."""
        clock, power, bot, restarted = [10_000.0], [1000.0], mock.AsyncMock(), []
        app = mock.Mock(bot_data={})
        ctx = mock.Mock(application=app, bot=bot)
        state = st("tunnel", since=9_990.0, tunnel=0)
        mem = uplink.new_memory()
        with mock.patch.object(uplink, "_mem", lambda a: mem), mock.patch.object(uplink, "fetch_status", lambda: state), \
                mock.patch.object(uplink, "uptime", lambda: power[0]), mock.patch.object(uplink, "write_memory"), \
                mock.patch.object(uplink, "_tell", mock.AsyncMock(return_value=True)), \
                mock.patch.object(uplink, "restart_tunnel", lambda: restarted.append(power[0]) or (True, "")), \
                mock.patch.object(uplink.time, "time", lambda: clock[0]):
            asyncio.run(uplink._watch(ctx))
            clock[0] += 360                 # one minute later, the time of day is corrected by 5 more
            power[0] += 60
            asyncio.run(uplink._watch(ctx))
            self.assertEqual(restarted, [])
            for _ in range(5):              # and a tunnel that really stays down is still restarted
                clock[0] += 60
                power[0] += 60
                asyncio.run(uplink._watch(ctx))
        self.assertEqual(restarted, [1300.0])

    def test_restart_names_the_tunnel_container_only(self):
        with mock.patch.object(uplink.subprocess, "run") as run_:
            run_.return_value = mock.Mock(returncode=0, stdout="cloudflared\n", stderr="")
            self.assertTrue(uplink.restart_tunnel()[0])
        self.assertEqual(run_.call_args[0][0], ["docker", "restart", "cloudflared"])


class Words(unittest.TestCase):
    INC = {"start": 1000.0, "end": 1000.0 + 4080, "worst": "internet", "max_loss": 0.39, "min_answered": 0.25,
           "tunnel_down": 720, "states": {"degraded": 2880, "tunnel": 720, "internet": 480}}

    def test_report_says_when_how_bad_and_how_long(self):
        text = uplink.report(self.INC)
        self.assertIn("The uplink is back", text)
        self.assertIn("(1 h 8 min)", text)
        self.assertIn("no internet", text)
        self.assertIn("39% of the Pi's packets", text)
        self.assertIn("no connection for about 12 min", text)
        self.assertLess(len(text), 4000)

    def test_screen_for_each_state(self):
        mem = uplink.new_memory()
        text, kb = uplink.render(st(), mem, 2000.0)
        self.assertIn("All good", text)
        self.assertIn("No incident on record yet", text)
        text, _ = uplink.render(st("degraded", retrans_ratio=0.2), mem, 2000.0)
        self.assertIn("The line is dropping packets", text)
        self.assertIn("❌ Packets sent again · 20.00%", text)
        text, _ = uplink.render(st("tunnel", tunnel=0, public={"ok": False, "status": 530}), mem, 2000.0)
        self.assertIn("❌ Tunnel · 0 connections", text)
        self.assertIn("HTTP 530", text)
        datas = [b.callback_data for row in kb.inline_keyboard for b in row]
        self.assertTrue(all(d.startswith(("upk:", "mn:")) for d in datas))

    def test_screen_when_the_monitor_is_not_there(self):
        text, kb = uplink.render(None, uplink.new_memory(), 2000.0)
        self.assertIn("doesn't answer", text)
        self.assertNotIn("upk:t", [b.callback_data for row in kb.inline_keyboard for b in row])   # nothing to restart

    def test_running_and_past_incidents_are_listed(self):
        mem = uplink.new_memory()
        mem["incidents"] = [self.INC]
        mem["open"] = {"start": 9000.0, "end": None, "worst": "degraded", "states": {"degraded": 180}}
        text, _ = uplink.render(st("degraded", since=9000.0), mem, 9300.0)
        self.assertIn("Incident running", text)
        self.assertIn("Last incidents", text)
        self.assertIn("up to 39% of packets re-sent", text)
        self.assertIn("tunnel down 12 min", uplink.render_incidents(mem, 9300.0)[0])


class Reading(unittest.TestCase):
    def answer(self, body):
        cm = mock.MagicMock()
        cm.__enter__.return_value.read.return_value = json.dumps(body).encode()
        return cm

    def test_a_stale_or_odd_answer_is_no_answer(self):
        with mock.patch.object(uplink.urllib.request, "urlopen", return_value=self.answer(st())):
            self.assertEqual(uplink.fetch_status()["state"], "ok")
        with mock.patch.object(uplink.urllib.request, "urlopen", return_value=self.answer(st(fresh=False))):
            self.assertIsNone(uplink.fetch_status())
        with mock.patch.object(uplink.urllib.request, "urlopen", return_value=self.answer({"state": "weird", "fresh": True})):
            self.assertIsNone(uplink.fetch_status())
        with mock.patch.object(uplink.urllib.request, "urlopen", side_effect=ConnectionRefusedError):
            self.assertIsNone(uplink.fetch_status())


class Heartbeat(unittest.TestCase):
    URL = "https://hc.example/ping/0123-secret-uuid"

    def test_pings_and_fails_over_to_the_fail_address(self):
        ok = mock.MagicMock()
        ok.__enter__.return_value.status = 200
        with mock.patch.object(uplink, "HEARTBEAT_URL", self.URL), \
                mock.patch.object(uplink.urllib.request, "urlopen", return_value=ok) as op:
            self.assertTrue(uplink.heartbeat(False, "All good"))
            self.assertEqual(op.call_args[0][0].full_url, self.URL)
            self.assertTrue(uplink.heartbeat(True, "The line is dropping packets"))
            self.assertEqual(op.call_args[0][0].full_url, self.URL + "/fail")

    def test_the_address_is_never_printed(self):
        out = io.StringIO()
        with mock.patch.object(uplink, "HEARTBEAT_URL", self.URL), \
                mock.patch.object(uplink.urllib.request, "urlopen", side_effect=OSError(f"can't reach {self.URL}")), \
                contextlib.redirect_stdout(out):
            self.assertFalse(uplink.heartbeat(False, "x"))
        self.assertNotIn("secret", out.getvalue())
        self.assertNotIn("hc.example", out.getvalue())

    def test_no_address_no_ping(self):
        with mock.patch.object(uplink, "HEARTBEAT_URL", ""), mock.patch.object(uplink.urllib.request, "urlopen") as op:
            self.assertFalse(uplink.heartbeat(False, "x"))
        op.assert_not_called()


class OneCheckAtATime(unittest.TestCase):
    def test_a_check_that_still_runs_makes_the_next_one_skip(self):
        import asyncio
        calls = []

        async def slow(_context):
            calls.append("start")
            await asyncio.sleep(0.05)

        async def scenario():
            with mock.patch.object(uplink, "_watch", slow), mock.patch.object(uplink, "OWNER_ID", 1):
                await asyncio.gather(uplink.watch_job(None), uplink.watch_job(None))
                await uplink.watch_job(None)          # the lock is free again

        asyncio.run(scenario())
        self.assertEqual(calls, ["start", "start"])   # two of the three ran: the overlapping one skipped


if __name__ == "__main__":
    unittest.main()
