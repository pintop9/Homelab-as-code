import os
import time
import unittest
from unittest import mock

import scheduler


class ParseTests(unittest.TestCase):
    def test_default_style_entry(self):
        self.assertEqual(scheduler.parse_schedule("kometa=02:50-07:00"), {"kometa": [(170, 420)]})

    def test_several_entries_and_windows(self):
        got = scheduler.parse_schedule("kometa=02:50-07:00; bazarr=01:00-08:00+18:00-20:00")
        self.assertEqual(got["bazarr"], [(60, 480), (1080, 1200)])

    def test_off_and_bad_entries(self):
        self.assertEqual(scheduler.parse_schedule("off"), {})
        self.assertEqual(scheduler.parse_schedule(""), {})
        self.assertEqual(scheduler.parse_schedule("kometa=25:00-07:00; ;x; -bad=01:00-02:00"), {})


class WindowTests(unittest.TestCase):
    def test_same_day(self):
        w = [(170, 420)]
        self.assertTrue(scheduler.in_window(w, 170))
        self.assertTrue(scheduler.in_window(w, 419))
        self.assertFalse(scheduler.in_window(w, 420))
        self.assertFalse(scheduler.in_window(w, 100))

    def test_crosses_midnight(self):
        w = [(22 * 60, 6 * 60)]
        self.assertTrue(scheduler.in_window(w, 23 * 60))
        self.assertTrue(scheduler.in_window(w, 60))
        self.assertFalse(scheduler.in_window(w, 12 * 60))

    def test_next_change(self):
        self.assertEqual(scheduler.next_change([(170, 420)], 160), 10)
        self.assertEqual(scheduler.next_change([(170, 420)], 400), 20)


class EnvTests(unittest.TestCase):
    def test_bad_busy_cpu_falls_back(self):
        for val, want in (("abc", 10.0), ("", 10.0), ("15%", 15.0), ("7.5", 7.5)):
            with mock.patch.dict(scheduler.os.environ, {"SCHEDULE_BUSY_CPU": val}):
                self.assertEqual(scheduler._float("SCHEDULE_BUSY_CPU", 10.0), want)


class RunOnceTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        scheduler._state.update(enabled=True, stopped={}, waiting={}, last={})
        self.p = [mock.patch.object(scheduler, "SCHEDULE", {"kometa": [(170, 420)]}),
                  mock.patch.object(scheduler, "_save", lambda: None)]
        for p in self.p:
            p.start()

    def tearDown(self):
        for p in self.p:
            p.stop()

    def _docker(self, info):
        def fake(name, *args, timeout=60):
            self.calls.append(args)
            if args[0] == "inspect":
                return 0, info
            if args[0] == "stats":
                return 0, self.cpu
            return 0, ""
        return fake

    def _at(self, hh, mm):
        return time.mktime((2026, 12, 10, hh, mm, 0, 0, 0, -1))

    def test_stops_outside_window_and_remembers_policy(self):
        self.cpu = "0.5%"
        with mock.patch.object(scheduler, "_docker", self._docker("true false unless-stopped")):
            changes = scheduler.run_once(self._at(12, 0))
        self.assertIn(("update", "--restart=no", "kometa"), self.calls)
        self.assertIn(("stop", "kometa"), self.calls)
        self.assertEqual(scheduler._state["stopped"], {"kometa": "unless-stopped"})
        self.assertTrue(changes)

    def test_container_without_restart_policy_keeps_none(self):
        self.cpu = "0.5%"
        with mock.patch.object(scheduler, "_docker", self._docker("true false no")):
            scheduler.run_once(self._at(12, 0))
        self.assertEqual(scheduler._state["stopped"], {"kometa": "no"})
        with mock.patch.object(scheduler, "_docker", self._docker("false false no")):
            scheduler.run_once(self._at(3, 0))
        self.assertIn(("update", "--restart=no", "kometa"), self.calls)
        self.assertNotIn(("update", "--restart=unless-stopped", "kometa"), self.calls)
        self.assertIn(("start", "kometa"), self.calls)

    def test_docker_hiccup_keeps_ownership(self):
        scheduler._state["stopped"] = {"kometa": "unless-stopped"}
        fake = lambda name, *a, timeout=60: (1, "Cannot connect to the Docker daemon")
        with mock.patch.object(scheduler, "_docker", fake):
            scheduler.run_once(self._at(3, 0))
            scheduler.restore_all()
        self.assertEqual(scheduler._state["stopped"], {"kometa": "unless-stopped"})

    def test_unscheduled_container_is_started_again(self):
        scheduler._state["stopped"] = {"kometa": "unless-stopped"}
        with mock.patch.object(scheduler, "SCHEDULE", {}), \
             mock.patch.object(scheduler, "_docker", self._docker("false false no")):
            changes = scheduler.run_once(self._at(12, 0))
        self.assertIn(("update", "--restart=unless-stopped", "kometa"), self.calls)
        self.assertIn(("start", "kometa"), self.calls)
        self.assertEqual(scheduler._state["stopped"], {})
        self.assertTrue(changes)

    def test_turned_off_scheduler_starts_what_it_stopped(self):
        scheduler._state.update(enabled=False, stopped={"kometa": "unless-stopped"})
        with mock.patch.object(scheduler, "_docker", self._docker("false false no")):
            scheduler.run_once(self._at(12, 0))
        self.assertIn(("start", "kometa"), self.calls)
        self.assertEqual(scheduler._state["stopped"], {})

    def test_failed_policy_restore_is_kept_and_retried(self):
        scheduler._state["stopped"] = {"kometa": "unless-stopped"}

        def fake(name, *args, timeout=60):
            self.calls.append(args)
            if args[0] == "inspect":
                return 0, "false false no"
            return (1, "update failed") if args[0] == "update" else (0, "")

        with mock.patch.object(scheduler, "_docker", fake):
            changes = scheduler.run_once(self._at(3, 0))
        self.assertIn(("start", "kometa"), self.calls)
        self.assertEqual(scheduler._state["stopped"], {"kometa": "unless-stopped"})   # kept for next round
        self.assertIn("restart policy", changes[0])
        with mock.patch.object(scheduler, "_docker", self._docker("true false no")):
            scheduler.run_once(self._at(3, 5))
        self.assertIn(("update", "--restart=unless-stopped", "kometa"), self.calls)
        self.assertEqual(scheduler._state["stopped"], {})

    def test_start_message_names_the_window_that_opened(self):
        scheduler._state["stopped"] = {"bazarr": "unless-stopped"}
        with mock.patch.object(scheduler, "SCHEDULE", {"bazarr": [(60, 480), (1080, 1200)]}), \
             mock.patch.object(scheduler, "_docker", self._docker("false false no")):
            changes = scheduler.run_once(self._at(18, 30))
        self.assertIn("18:00", changes[0])

    def test_busy_container_waits(self):
        self.cpu = "85.0%"
        with mock.patch.object(scheduler, "_docker", self._docker("true false unless-stopped")):
            scheduler.run_once(self._at(12, 0))
        self.assertNotIn(("stop", "kometa"), self.calls)

    def test_starts_only_what_it_stopped(self):
        with mock.patch.object(scheduler, "_docker", self._docker("false false no")):
            scheduler.run_once(self._at(3, 0))
        self.assertNotIn(("start", "kometa"), self.calls)      # stopped by hand: left alone
        scheduler._state["stopped"] = {"kometa": "unless-stopped"}
        with mock.patch.object(scheduler, "_docker", self._docker("false false no")):
            scheduler.run_once(self._at(3, 0))
        self.assertIn(("update", "--restart=unless-stopped", "kometa"), self.calls)
        self.assertIn(("start", "kometa"), self.calls)
        self.assertEqual(scheduler._state["stopped"], {})

    def test_leaves_paused_containers_alone(self):
        with mock.patch.object(scheduler, "_docker", self._docker("true true unless-stopped")):
            scheduler.run_once(self._at(12, 0))
        self.assertEqual([c for c in self.calls if c[0] != "inspect"], [])


class ManualTests(unittest.TestCase):
    """`qbittorrent=manual`: off until ▶️ Start in /schedule, then on until ⏹ Stop."""

    def setUp(self):
        self.calls = []
        self.cpu = "80%"          # busy: a manual container is stopped anyway
        scheduler._state.update(enabled=True, stopped={}, waiting={}, last={}, manual=[])
        self.p = [mock.patch.object(scheduler, "SCHEDULE", {"qbittorrent": []}),
                  mock.patch.object(scheduler, "_save", lambda: None)]
        for p in self.p:
            p.start()

    def tearDown(self):
        for p in self.p:
            p.stop()
        scheduler._state.update(manual=[], stopped={})

    def _docker(self, info, start_rc=0):
        def fake(name, *args, timeout=60):
            self.calls.append(args)
            if args[0] == "inspect":
                return 0, info
            if args[0] == "stats":
                return 0, self.cpu
            if args[0] == "start":
                return start_rc, "" if start_rc == 0 else "joining network namespace: No such container"
            return 0, ""
        return fake

    def test_parse(self):
        got = scheduler.parse_schedule("kometa=02:50-07:00; qbittorrent=manual")
        self.assertEqual(got, {"kometa": [(170, 420)], "qbittorrent": []})
        self.assertEqual(scheduler.parse_schedule("-bad=manual"), {})

    def test_running_one_is_stopped_at_once_even_when_busy(self):
        with mock.patch.object(scheduler, "_docker", self._docker("true false unless-stopped")):
            scheduler.run_once()
        self.assertIn(("stop", "qbittorrent"), self.calls)
        self.assertNotIn("stats", [c[0] for c in self.calls])
        self.assertEqual(scheduler._state["stopped"], {"qbittorrent": "unless-stopped"})
        self.assertTrue(scheduler.parked("qbittorrent"))

    def test_stays_off_until_started(self):
        with mock.patch.object(scheduler, "_docker", self._docker("false false no")):
            self.assertEqual(scheduler.run_once(), [])
        self.assertNotIn("start", [c[0] for c in self.calls])

    def test_start_from_the_bot_also_when_stopped_by_hand(self):
        scheduler._state["manual"] = ["qbittorrent"]
        with mock.patch.object(scheduler, "_docker", self._docker("false false no")):
            changes = scheduler.run_once()
        self.assertIn(("start", "qbittorrent"), self.calls)
        self.assertIn(("update", "--restart=unless-stopped", "qbittorrent"), self.calls)
        self.assertIn("started", changes[0])
        self.assertFalse(scheduler.parked("qbittorrent"))

    def test_started_one_is_left_running(self):
        scheduler._state["manual"] = ["qbittorrent"]
        with mock.patch.object(scheduler, "_docker", self._docker("true false unless-stopped")):
            self.assertEqual(scheduler.run_once(), [])
        self.assertNotIn("stop", [c[0] for c in self.calls])

    def test_failed_start_falls_back_to_compose(self):
        scheduler._state["manual"] = ["qbittorrent"]
        with mock.patch.object(scheduler, "_docker", self._docker("false false no", start_rc=1)), \
             mock.patch.object(scheduler, "_compose_up", return_value=True) as up:
            changes = scheduler.run_once()
        up.assert_called_once_with("qbittorrent")
        self.assertIn("made anew", changes[0])

    def test_failed_start_and_compose_is_reported(self):
        scheduler._state["manual"] = ["qbittorrent"]
        with mock.patch.object(scheduler, "_docker", self._docker("false false no", start_rc=1)), \
             mock.patch.object(scheduler, "_compose_up", return_value=False):
            changes = scheduler.run_once()
        self.assertIn("start failed", changes[0])

    def test_buttons(self):
        text, kb = scheduler._render()
        data = [b.callback_data for row in kb.inline_keyboard for b in row]
        self.assertIn("cs:on:qbittorrent", data)
        scheduler._state["manual"] = ["qbittorrent"]
        data = [b.callback_data for row in scheduler._render()[1].inline_keyboard for b in row]
        self.assertIn("cs:of:qbittorrent", data)

    def _tap(self, data):
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        query = SimpleNamespace(data=data, answer=AsyncMock(), edit_message_text=AsyncMock())
        update = SimpleNamespace(callback_query=query, effective_user=SimpleNamespace(id=scheduler.OWNER_ID))
        with mock.patch.object(scheduler, "run_once", return_value=[]) as once:
            asyncio.run(scheduler.on_callback(update, SimpleNamespace(bot=AsyncMock())))
        return query, once

    def test_start_and_stop_taps(self):
        query, once = self._tap("cs:on:qbittorrent")
        self.assertEqual(scheduler._state["manual"], ["qbittorrent"])
        once.assert_called_once()
        self.assertIn("Stop qbittorrent", str(query.edit_message_text.call_args))
        self._tap("cs:on:qbittorrent")                       # a second tap doesn't list it twice
        self.assertEqual(scheduler._state["manual"], ["qbittorrent"])
        query, _ = self._tap("cs:of:qbittorrent")
        self.assertEqual(scheduler._state["manual"], [])
        self.assertIn("Start qbittorrent", str(query.edit_message_text.call_args))

    def test_tap_for_a_container_that_is_not_manual_does_nothing(self):
        self._tap("cs:on:plex")
        self.assertEqual(scheduler._state["manual"], [])

    def test_scheduler_off_means_not_parked(self):
        scheduler._state["enabled"] = False
        self.assertFalse(scheduler.parked("qbittorrent"))

    def test_windowed_container_is_never_parked(self):
        with mock.patch.object(scheduler, "SCHEDULE", {"kometa": [(170, 420)]}):
            self.assertFalse(scheduler.parked("kometa"))


if __name__ == "__main__":
    unittest.main()
