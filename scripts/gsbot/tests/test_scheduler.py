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


if __name__ == "__main__":
    unittest.main()
