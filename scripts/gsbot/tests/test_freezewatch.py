"""Freeze watch: a running app that stops answering is restarted once, never in a loop."""
import http.server
import os
import socket
import threading
import unittest
from unittest import mock

import freezewatch as fw

OK = {"answered": True, "detail": "", "reason": ""}
FROZEN = {"answered": False, "detail": "no answer in 10 s", "reason": ""}


def run(state, results, now, **kw):
    kw.setdefault("strikes", 3)
    kw.setdefault("cooldown", 6 * 3600)
    kw.setdefault("max_at_once", 2)
    kw.setdefault("interval", 120)
    return fw.decide(state, results, now, **kw)


class DecideTests(unittest.TestCase):
    def test_answering_apps_do_nothing(self):
        state = {}
        for i in range(10):
            self.assertEqual(run(state, {"sonarr": OK, "plex": OK}, 1000 + i * 120), [])
        self.assertEqual(state["strikes"], {})

    def test_restarts_after_three_checks_without_an_answer(self):
        state = {}
        self.assertEqual(run(state, {"sonarr": FROZEN}, 1000), [])
        self.assertEqual(run(state, {"sonarr": FROZEN}, 1120), [])
        acts = run(state, {"sonarr": FROZEN}, 1240)
        self.assertEqual([(a["do"], a["apps"]) for a in acts], [("restart", ["sonarr"])])
        self.assertEqual(acts[0]["since"], 1000)

    def test_one_answer_resets_the_count(self):
        state = {}
        run(state, {"radarr": FROZEN}, 1000)
        run(state, {"radarr": FROZEN}, 1120)
        run(state, {"radarr": OK}, 1240)
        self.assertEqual(run(state, {"radarr": FROZEN}, 1360), [])
        self.assertEqual(run(state, {"radarr": FROZEN}, 1480), [])

    def test_never_a_restart_loop(self):
        state, t = {}, 1000
        for _ in range(3):
            acts = run(state, {"plex": FROZEN}, t)
            t += 120
        self.assertEqual(acts[0]["do"], "restart")
        # frozen again within the cooldown: one alert, no restart, then quiet
        kinds = []
        for _ in range(20):
            kinds += [a["do"] for a in run(state, {"plex": FROZEN}, t)]
            t += 120
        self.assertEqual(kinds, ["again"])

    def test_restart_allowed_again_after_the_cooldown(self):
        state = {}
        for t in (0, 120, 240):
            acts = run(state, {"plex": FROZEN}, t)
        self.assertEqual(acts[0]["do"], "restart")
        t = 240 + 6 * 3600 + 1
        acts = []
        for i in range(3):
            acts += run(state, {"plex": FROZEN}, t + i * 120)
        self.assertIn("restart", [a["do"] for a in acts])

    def test_not_frozen_reasons_never_count(self):
        state = {}
        for reason in ("paused", "not running", "starting", "vpn", "absent"):
            for i in range(5):
                r = {"answered": False, "detail": "", "reason": reason}
                self.assertEqual(run(state, {"jackett": r}, 1000 + i * 120), [])
            self.assertNotIn("jackett", state["strikes"])

    def test_absent_app_is_left_out_for_a_while(self):
        state = {}
        run(state, {"jellyfin": {"answered": False, "detail": "", "reason": "absent"}}, 1000)
        self.assertGreater(state["absent"]["jellyfin"], 1000 + 1800)

    def test_many_frozen_together_alerts_once_and_restarts_none(self):
        state, apps = {}, ("sonarr", "radarr", "plex")
        kinds = []
        for i in range(10):
            kinds += [(a["do"], tuple(a["apps"])) for a in run(state, {a: FROZEN for a in apps}, 1000 + i * 120)]
        self.assertEqual(kinds, [("many", ("plex", "radarr", "sonarr"))])

    def test_two_at_once_are_still_restarted(self):
        state = {}
        for t in (0, 120, 240):
            acts = run(state, {"sonarr": FROZEN, "radarr": FROZEN}, t)
        self.assertEqual(sorted(a["apps"][0] for a in acts if a["do"] == "restart"), ["radarr", "sonarr"])

    def test_old_counts_are_dropped_after_the_bot_was_off(self):
        state = {}
        run(state, {"sonarr": FROZEN}, 1000)
        run(state, {"sonarr": FROZEN}, 1120)
        self.assertEqual(run(state, {"sonarr": FROZEN}, 1120 + 3600), [])
        self.assertEqual(state["strikes"]["sonarr"], 1)


class ReasonTests(unittest.TestCase):
    def view(self, **kw):
        v = {"exists": True, "running": True, "paused": False, "restarting": False, "age": 10_000}
        v.update(kw)
        return v

    def test_frozen_only_when_running_and_settled(self):
        self.assertEqual(fw.frozen_reason(self.view()), "")
        self.assertEqual(fw.frozen_reason({"exists": False}), "absent")
        self.assertEqual(fw.frozen_reason(self.view(running=False)), "not running")
        self.assertEqual(fw.frozen_reason(self.view(restarting=True)), "not running")
        self.assertEqual(fw.frozen_reason(self.view(paused=True)), "paused")
        self.assertEqual(fw.frozen_reason(self.view(age=5)), "starting")
        self.assertEqual(fw.frozen_reason(self.view(), vpn_ok=False), "vpn")
        self.assertEqual(fw.frozen_reason(fw.container_view({"_unknown": True}, 0)), "docker didn't answer")

    def test_container_view_reads_docker_state(self):
        c = {"State": {"Running": True, "Paused": True, "Restarting": False,
                       "StartedAt": "2026-12-17T00:00:00.123456789Z"}}
        v = fw.container_view(c, 1797465600 + 60)   # 2026-12-17T00:01:00Z
        self.assertTrue(v["running"] and v["paused"])
        self.assertAlmostEqual(v["age"], 60, delta=1)

    def test_clock_jump_after_a_power_cut_doesnt_make_a_new_container_old(self):
        # started at 00:00 by the Pi's old clock; the time sync then moved it 2 h ahead,
        # but the Pi has only been up 4 minutes: the container is at most 4 minutes old
        c = {"State": {"Running": True, "StartedAt": "2026-12-17T00:00:00Z"}}
        v = fw.container_view(c, 1797465600 + 7200, up=240)
        self.assertEqual(v["age"], 240)
        self.assertEqual(fw.frozen_reason(v), "starting")
        # without a known uptime (the media PC) Docker's time is all there is
        self.assertAlmostEqual(fw.container_view(c, 1797465600 + 7200)["age"], 7200, delta=1)

    def test_nothing_is_restarted_while_the_pi_is_just_starting(self):
        with mock.patch.object(fw, "BOOT_QUIET", 900):
            self.assertEqual(fw.frozen_reason(self.view(uptime=600)), "Pi just started")
            self.assertEqual(fw.frozen_reason(self.view(uptime=901)), "")
            self.assertEqual(fw.frozen_reason(self.view()), "")          # uptime unknown: no wait

    def test_the_media_pcs_apps_dont_use_the_pis_uptime(self):
        import media_host
        with mock.patch.object(fw, "uptime", return_value=60.0):
            with mock.patch.object(media_host, "on_media", return_value=True):
                self.assertIsNone(fw.host_uptime("jellyfin"))
            with mock.patch.object(media_host, "on_media", return_value=False):
                self.assertEqual(fw.host_uptime("jellyfin"), 60.0)

    def test_uptime_ignores_the_time_of_day(self):
        up = fw.uptime()
        if up is not None:                       # Linux: CLOCK_BOOTTIME
            self.assertGreater(up, 0)
            with mock.patch("time.time", return_value=0):
                self.assertGreater(fw.uptime(), 0)


# The Pi's CI runner may only reach 127.0.0.1 on TCP ports 47800-47899
# (scripts/ci/install-pi-runner.sh), so the test servers listen there.
def _bind_ci_port(make):
    last = None
    for port in range(47800, 47900):
        try:
            return make(port)
        except OSError as e:
            last = e
    raise last


def _listening_socket(port):
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", port))
    except OSError:
        s.close()
        raise
    s.listen(1)
    return s


class _Slow(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        self.send_response(401)
        self.end_headers()

    def log_message(self, *a):
        pass


class ProbeTests(unittest.TestCase):
    def test_any_answer_counts_and_no_answer_does_not(self):
        srv = _bind_ci_port(lambda port: http.server.HTTPServer(("127.0.0.1", port), _Slow))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with mock.patch.dict(os.environ, {"SONARR_URL": f"http://127.0.0.1:{srv.server_port}/"}):
                self.assertEqual(fw.check_url("sonarr"), f"http://127.0.0.1:{srv.server_port}/ping")
                self.assertTrue(fw.probe("sonarr", 2)[0])        # 401 still means it's alive
        finally:
            srv.shutdown()
            srv.server_close()
        # a socket that accepts but never answers: frozen
        hang = _bind_ci_port(_listening_socket)
        try:
            with mock.patch.dict(os.environ, {"PLEX_URL": f"http://127.0.0.1:{hang.getsockname()[1]}"}):
                answered, detail = fw.probe("plex", 1)
            self.assertFalse(answered)
            self.assertIn("no answer", detail)
        finally:
            hang.close()

    def test_watched_apps_respect_skips(self):
        env = {"FREEZE_APPS": "sonarr,radarr,plex,bogus", "FREEZE_SKIP": "radarr",
               "CONTAINER_SCHEDULE": "plex=01:00-02:00", "AVAILABILITY_SKIP": ""}
        with mock.patch.dict(os.environ, env):
            self.assertEqual(fw.watched_apps(), ["sonarr"])


class TextTests(unittest.TestCase):
    def test_messages_are_plain_and_name_the_app(self):
        t = fw.restart_text("sonarr", 360, "no answer in 10 s", True, True)
        self.assertIn("Sonarr was frozen", t)
        self.assertIn("6 min", t)
        self.assertIn("Jackett", fw.again_text("jackett", 600, ""))
        self.assertIn("Plex, Sonarr", fw.many_text(["plex", "sonarr"]).replace("Radarr, ", ""))


class JobTests(unittest.IsolatedAsyncioTestCase):
    async def test_job_restarts_then_reports_once(self):
        import tempfile
        sent = []

        class Bot:
            async def send_message(self, chat, text, **kw):
                sent.append((text, kw.get("reply_markup")))

        ctx = mock.Mock(bot=Bot())
        frozen = {"plex": dict(FROZEN)}
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(fw, "STATE_FILE", os.path.join(d, "s.json")), \
                mock.patch.object(fw, "_alert_log", None), \
                mock.patch.object(fw, "STRIKES", 2), \
                mock.patch.object(fw, "look", return_value=frozen), \
                mock.patch.object(fw, "restart", return_value=(True, True, "")) as rs:
            orig = fw.decide
            with mock.patch.object(fw, "decide", lambda st, r, now: orig(st, r, now, strikes=2)):
                for _ in range(6):
                    await fw.watch_job(ctx)
        self.assertEqual(rs.call_count, 1)
        self.assertEqual(len(sent), 2)                # the restart, then one "frozen again"
        self.assertIn("Plex was frozen", sent[0][0])
        self.assertIsNone(sent[0][1])
        self.assertIn("Plex is frozen again", sent[1][0])
        self.assertIsNotNone(sent[1][1])


class RestartTests(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(fw, "host_uptime", return_value=86400.0)   # a Pi that's been up a day
        p.start()
        self.addCleanup(p.stop)

    def test_app_that_recovered_meanwhile_is_not_restarted(self):
        import autodiag
        running = {"State": {"Running": True, "StartedAt": "2020-01-01T00:00:00Z"}}
        with mock.patch.object(fw, "inspect", return_value=running), \
                mock.patch.object(fw, "probe", return_value=(True, "")), \
                mock.patch.object(autodiag, "restart_container") as rc:
            restarted, _answers, why = fw.restart("plex")
        self.assertFalse(restarted)
        self.assertEqual(why, "skipped: answers again")
        rc.assert_not_called()

    def test_jackett_waits_for_the_vpn(self):
        import autodiag
        running = {"State": {"Running": True, "StartedAt": "2020-01-01T00:00:00Z"}}
        with mock.patch.object(fw, "inspect", return_value=running), \
                mock.patch.object(fw, "vpn_ok_for", return_value=False), \
                mock.patch.object(fw, "probe", return_value=(False, "")), \
                mock.patch.object(autodiag, "restart_container") as rc:
            self.assertEqual(fw.restart("jackett")[2], "skipped: vpn")
        rc.assert_not_called()


class ButtonTests(unittest.IsolatedAsyncioTestCase):
    async def test_logs_button_stays_out_of_the_alert_history(self):
        import autodiag
        log = mock.Mock()
        bot = mock.AsyncMock()
        q = mock.AsyncMock(data="fz:lg:sonarr")
        upd = mock.Mock(callback_query=q, effective_user=mock.Mock(id=7))
        with mock.patch.object(fw, "OWNER_ID", 7), mock.patch.object(fw, "_alert_log", log), \
                mock.patch.object(autodiag, "container_logs", return_value="line"):
            await fw.on_callback(upd, mock.Mock(bot=bot))
        bot.send_message.assert_awaited_once()
        log.note.assert_not_called()


if __name__ == "__main__":
    unittest.main()
