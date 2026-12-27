"""📈 Grafana's alert rules take over disk / read-only / heat / RAM / load alerts only once they can
reach Telegram and Grafana answers; until then (and when it stops answering) the bot checks them."""
import os
import shutil
import tempfile
import unittest
from unittest import mock
from unittest.mock import AsyncMock, patch

import grafana_alerts as ga


class GrafanaAlerts(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.env = os.path.join(self.dir, ".env")
        p = mock.patch.dict(ga._state, {"at": 0.0, "active": False, "why": "", "fails": 0})
        p.start()
        self.addCleanup(p.stop)
        for name, value in (("_repo_dir", lambda: self.dir), ("_media_remote", lambda: False)):
            q = mock.patch.object(ga, name, value)
            q.start()
            self.addCleanup(q.stop)
        e = mock.patch.dict(os.environ, {"ALERTS_VIA_GRAFANA": "auto"})
        e.start()
        self.addCleanup(e.stop)

    def _write(self, text):
        with open(self.env, "w") as f:
            f.write(text)

    def _filled(self):
        self._write("PI_ROLES=media,monitoring\nGRAFANA_TELEGRAM_BOT_TOKEN=\"123:abc\"\n"
                    "export GRAFANA_TELEGRAM_CHAT_ID=42  # me\n")

    def test_no_env_file_means_not_configured(self):
        self.assertFalse(ga.telegram_configured())

    def test_compose_stand_ins_and_empty_values_are_not_configured(self):
        for text in ("GRAFANA_TELEGRAM_BOT_TOKEN=\nGRAFANA_TELEGRAM_CHAT_ID=\n",
                     "GRAFANA_TELEGRAM_BOT_TOKEN=not-set\nGRAFANA_TELEGRAM_CHAT_ID=0\n",
                     "GRAFANA_TELEGRAM_BOT_TOKEN=123:abc\n",
                     "#GRAFANA_TELEGRAM_BOT_TOKEN=123:abc\nGRAFANA_TELEGRAM_CHAT_ID=42\n"):
            self._write(text)
            self.assertFalse(ga.telegram_configured(), text)

    def test_both_values_filled(self):
        self._filled()
        self.assertTrue(ga.telegram_configured())

    def test_bot_keeps_its_checks_while_telegram_is_empty(self):
        with mock.patch.object(ga, "grafana_up", side_effect=AssertionError("no need to ask")):
            active, why = ga.status(now=1000)
        self.assertFalse(active)
        self.assertIn("Telegram", why)

    def test_grafana_takes_over_when_configured_and_up(self):
        self._filled()
        with mock.patch.object(ga, "grafana_up", return_value=True):
            self.assertEqual(ga.status(now=1000)[0], True)

    def test_media_on_another_machine_keeps_the_bot_checking(self):
        self._filled()
        with mock.patch.object(ga, "_media_remote", return_value=True), \
                mock.patch.object(ga, "grafana_up", return_value=True):
            self.assertFalse(ga.status(now=1000)[0])

    def test_looks_again_only_every_five_minutes(self):
        self._filled()
        with mock.patch.object(ga, "grafana_up", return_value=True) as up:
            ga.status(now=1000)
            ga.status(now=1000 + ga.CHECK_EVERY - 1)
            self.assertEqual(up.call_count, 1)
            ga.status(now=1000 + ga.CHECK_EVERY)
            self.assertEqual(up.call_count, 2)

    def test_a_grafana_restart_does_not_flip_it_back(self):
        self._filled()
        t = 1000
        with mock.patch.object(ga, "grafana_up", return_value=True):
            self.assertTrue(ga.status(now=t)[0])
        with mock.patch.object(ga, "grafana_up", return_value=False):
            for i in range(ga.FAILS_BEFORE_TAKEOVER - 1):
                t += ga.CHECK_EVERY
                self.assertTrue(ga.status(now=t)[0], f"look {i + 1}")
            t += ga.CHECK_EVERY
            self.assertFalse(ga.status(now=t)[0])      # 15 minutes without Grafana: the bot checks
        with mock.patch.object(ga, "grafana_up", return_value=True):
            t += ga.CHECK_EVERY
            self.assertTrue(ga.status(now=t)[0])

    def test_never_up_never_hands_over(self):
        self._filled()
        with mock.patch.object(ga, "grafana_up", return_value=False):
            self.assertFalse(ga.status(now=1000)[0])

    def test_on_and_off_force_it(self):
        with mock.patch.dict(os.environ, {"ALERTS_VIA_GRAFANA": "on"}), \
                mock.patch.object(ga, "grafana_up", side_effect=AssertionError("forced")):
            self.assertTrue(ga.status()[0])
            self.assertTrue(ga.cached()[0])
        self._filled()
        with mock.patch.dict(os.environ, {"ALERTS_VIA_GRAFANA": "off"}), \
                mock.patch.object(ga, "grafana_up", return_value=True):
            self.assertFalse(ga.status()[0])

    def test_unknown_mode_is_auto(self):
        with mock.patch.dict(os.environ, {"ALERTS_VIA_GRAFANA": "maybe"}):
            self.assertEqual(ga.mode(), "auto")

    def test_grafana_up_false_when_nothing_answers(self):
        self.assertFalse(ga.grafana_up("http://127.0.0.1:9", timeout=0.5))


class HermesWatch(unittest.TestCase):
    def test_skips_number_checks_while_grafana_sends_them(self):
        import hermes
        with patch.object(ga, "active", return_value=True), \
                patch.object(hermes.os, "getloadavg", side_effect=AssertionError("load read")), \
                patch.object(hermes, "_mem_avail_pct", side_effect=AssertionError("RAM read")), \
                patch.object(hermes, "_temp_c", side_effect=AssertionError("heat read")), \
                patch.object(hermes, "_disk_pct", side_effect=AssertionError("disk read")), \
                patch.object(hermes, "_throttled_now", return_value=0) as thr, \
                patch.object(hermes, "_containers", return_value=[]) as ct:
            self.assertEqual(hermes._check(), [])
        thr.assert_called_once()        # under-voltage still watched
        ct.assert_called_once()         # crashes / OOM still watched

    def test_checks_numbers_while_the_bot_handles_them(self):
        import hermes
        with patch.object(ga, "active", return_value=False), \
                patch.object(hermes.os, "getloadavg", return_value=(0.1, 0.1, 0.1)) as la, \
                patch.object(hermes, "_mem_avail_pct", return_value=50.0), \
                patch.object(hermes, "_temp_c", return_value=40.0), \
                patch.object(hermes, "DISK_PATHS", []), \
                patch.object(hermes, "_throttled_now", return_value=0), \
                patch.object(hermes, "_containers", return_value=[]):
            hermes._check()
        la.assert_called_once()


class SlowAlertJob(unittest.IsolatedAsyncioTestCase):
    async def _run(self, by_grafana):
        import gsbot2 as g
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        with patch.object(g, "ALERT_STATE_FILE", os.path.join(tmp, "s.json")), \
                patch.object(g, "_last_video_scan", 10 ** 12), \
                patch.object(ga, "active", return_value=by_grafana), \
                patch.object(g, "check_mounts", new_callable=AsyncMock) as mounts, \
                patch.object(g, "check_readonly", new_callable=AsyncMock) as ro, \
                patch.object(g, "check_disks", new_callable=AsyncMock) as disks:
            for f, n in ((mounts, "check_mounts"), (ro, "check_readonly"), (disks, "check_disks")):
                f.__name__ = n
            await g.slow_alert_job(None)
        return mounts, ro, disks

    async def test_disk_and_read_only_pause_while_grafana_sends_them(self):
        mounts, ro, disks = await self._run(True)
        mounts.assert_awaited_once()
        ro.assert_not_awaited()
        disks.assert_not_awaited()

    async def test_bot_checks_everything_otherwise(self):
        mounts, ro, disks = await self._run(False)
        mounts.assert_awaited_once()
        ro.assert_awaited_once()
        disks.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
