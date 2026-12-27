"""📍 VPN follows your location (vpn_follow.py) and the deduplicated VPN alerts (vpn.py)."""
import asyncio
import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import vpn
import vpn_follow as vf

SERVERS = {
    "version": 1,
    "surfshark": {"servers": [
        {"vpn": "wireguard", "country": "Netherlands", "city": "Amsterdam", "hostname": "nl-ams"},
        {"vpn": "wireguard", "country": "Germany", "city": "Frankfurt", "hostname": "de-fra"},
        {"vpn": "wireguard", "country": "Czech Republic", "city": "Prague", "hostname": "cz-prg"},
        {"vpn": "openvpn", "country": "Iceland", "city": "Reykjavik", "hostname": "is-rkv"},
    ]},
}
ENV = {"VPN_SERVICE_PROVIDER": "surfshark", "VPN_TYPE": "wireguard", "SERVER_COUNTRIES": "Netherlands"}


class Matching(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        path = os.path.join(self.tmp.name, "servers.json")
        with open(path, "w") as f:
            json.dump(SERVERS, f)
        p = patch.object(vf, "_servers_path", return_value=path)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)
        self.places = vf.provider_places(ENV)

    def test_norm(self):
        self.assertEqual(vf.norm("Türkiye"), "turkey")
        self.assertEqual(vf.norm("Korea, Republic of"), "south korea")
        self.assertEqual(vf.norm("Frankfurt"), "frankfurt")
        self.assertEqual(vf.norm("Czechia"), "czech republic")

    def test_server_list_is_filtered_by_vpn_type(self):
        self.assertIn("germany", self.places)
        self.assertNotIn("iceland", self.places)      # OpenVPN only, but we use WireGuard

    def test_pick_country_and_city(self):
        self.assertEqual(vf.pick({"country": "Germany", "city": "Frankfurt"}, self.places), ("Germany", "Frankfurt"))
        self.assertEqual(vf.pick({"country": "Czechia", "city": "Brno"}, self.places), ("Czech Republic", ""))
        self.assertEqual(vf.pick({"country": "Germany", "city": "Frankfurt"}, self.places, use_city=False),
                         ("Germany", ""))

    def test_pick_no_server_there(self):
        self.assertEqual(vf.pick({"country": "Iceland", "city": ""}, self.places), ("", ""))

    def test_pick_without_server_list_passes_the_name(self):
        self.assertEqual(vf.pick({"country": "germany", "city": "x"}, None), ("Germany", ""))

    def test_is_current(self):
        env = dict(ENV, SERVER_COUNTRIES="Germany", SERVER_CITIES="Frankfurt")
        self.assertTrue(vf.is_current(env, "Germany", ""))           # your city inside the country stays
        self.assertTrue(vf.is_current(env, "Germany", "Frankfurt"))
        self.assertFalse(vf.is_current(env, "Germany", "Haifa"))
        self.assertTrue(vf.is_current(dict(ENV, SERVER_COUNTRIES="Germany"), "Germany", "Frankfurt"))  # no extra restart
        self.assertFalse(vf.is_current(ENV, "Germany", ""))
        self.assertFalse(vf.is_current(dict(ENV, SERVER_COUNTRIES="Netherlands,Germany"), "Germany", ""))

    def test_is_current_with_a_city_list(self):
        env = dict(ENV, SERVER_COUNTRIES="Germany", SERVER_CITIES="Frankfurt,Haifa")
        self.assertTrue(vf.is_current(env, "Germany", "Frankfurt"))     # already one of them: no restart
        self.assertFalse(vf.is_current(env, "Germany", "Eilat"))

    def test_unreadable_country_names_match_nothing(self):
        data = {"surfshark": {"servers": [{"vpn": "wireguard", "country": "日本", "city": "x"},
                                          {"vpn": "wireguard", "country": "Germany", "city": "Frankfurt"}]}}
        path = os.path.join(self.tmp.name, "jp2.json")
        with open(path, "w") as f:
            json.dump(data, f)
        with patch.object(vf, "_servers_path", return_value=path):
            places = vf.provider_places(ENV)
        self.assertNotIn("", places)
        self.assertEqual(vf.pick({"country": "中国", "city": ""}, places), ("", ""))
        self.assertEqual(vf.pick({"country": "", "city": ""}, {"": {"name": "X", "cities": {}}}), ("", ""))

    def test_number_typo_in_env_uses_default(self):
        with patch.dict(os.environ, {"VPN_FOLLOW_MOVE_KM": "25km"}):
            self.assertEqual(vf._num("VPN_FOLLOW_MOVE_KM", 25), 25)
        with patch.dict(os.environ, {"VPN_FOLLOW_MOVE_KM": "40"}):
            self.assertEqual(vf._num("VPN_FOLLOW_MOVE_KM", 25), 40)

    def test_unreadable_city_names_never_match_no_city(self):
        data = {"surfshark": {"servers": [{"vpn": "wireguard", "country": "Japan", "city": "東京"}]}}
        path = os.path.join(self.tmp.name, "jp.json")
        with open(path, "w") as f:
            json.dump(data, f)
        with patch.object(vf, "_servers_path", return_value=path):
            places = vf.provider_places(ENV)
        self.assertEqual(places["japan"]["cities"], {})
        self.assertEqual(vf.pick({"country": "Japan", "city": ""}, places), ("Japan", ""))
        self.assertEqual(vf.pick({"country": "Japan", "city": "大阪"}, places), ("Japan", ""))

    def test_save_replaces_the_file_whole(self):
        path = os.path.join(self.tmp.name, "follow.json")
        with patch.object(vf, "STATE_FILE", path):
            vf.save({"enabled": False})
            with patch("json.dump", side_effect=OSError("disk full")):
                vf.save({"enabled": True, "here": {}})          # a failed write…
            self.assertFalse(vf.enabled())                       # …leaves the old setting intact
        self.assertFalse(os.path.exists(path + ".tmp"))


OWNER = 42


def _update(lat, lon, live=False, user=OWNER):
    chat = SimpleNamespace(send_message=AsyncMock())
    msg = SimpleNamespace(location=SimpleNamespace(latitude=lat, longitude=lon))
    return SimpleNamespace(effective_message=msg, effective_user=SimpleNamespace(id=user),
                           effective_chat=chat, edited_message=msg if live else None, message=msg)


class SharedLocation(unittest.TestCase):
    """on_location: a shared location moves the VPN only when the place changes, and says so in Telegram."""

    TLV = (32.08, 34.78)
    AMS = (52.37, 4.90)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = dict(ENV)
        for p in (patch.object(vf, "STATE_FILE", os.path.join(self.tmp.name, "vpn_follow_state.json")),
                  patch.object(vf, "DEFAULT_ON", True),
                  patch.object(vf, "_alert_log", None),
                  patch.object(vpn, "OWNER_ID", OWNER),
                  patch.object(vpn, "env_exists", return_value=True),
                  patch.object(vpn, "busy", return_value=False),
                  patch.object(vpn, "read_env", side_effect=lambda: dict(self.env)),
                  patch.object(vf, "provider_places", return_value=None)):
            p.start()
            self.addCleanup(p.stop)
        vf._LAST.clear()
        self.addCleanup(vf._LAST.clear)
        vf._FAILED_AT = 0.0
        self.addCleanup(setattr, vf, "_FAILED_AT", 0.0)
        self.bot = SimpleNamespace(send_message=AsyncMock())
        self.tasks = []
        self.ctx = SimpleNamespace(bot=self.bot, application=SimpleNamespace(create_task=self.tasks.append))
        self.lookups = 0

    def share(self, point, live=False, user=OWNER, change=(True, "✅ Connected via Frankfurt, IL · 1.2.3.4")):
        def fake_place(lat, lon):
            self.lookups += 1
            return ({"country": "Germany", "city": "Frankfurt"} if lat < 40
                    else {"country": "Netherlands", "city": "Amsterdam"})
        up = _update(*point, live=live, user=user)

        async def go():
            await vf.on_location(up, self.ctx)
            while self.tasks:
                await self.tasks.pop(0)
        with patch.object(vf, "place_of", side_effect=fake_place), \
                patch.object(vpn, "change_location", return_value=change) as ch:
            asyncio.run(go())
        return ch, up

    def texts(self):
        return [c.args[1] for c in self.bot.send_message.call_args_list]

    def test_moves_vpn_to_shared_country(self):
        ch, _ = self.share(self.TLV)
        ch.assert_called_once_with("Germany", "")
        self.assertIn("Moving the VPN", self.texts()[0])
        self.assertIn("Connected", self.texts()[1])

    def test_already_there(self):
        self.env["SERVER_COUNTRIES"] = "Germany"
        ch, up = self.share(self.TLV)
        ch.assert_not_called()
        self.assertIn("already there", up.effective_chat.send_message.call_args.args[0])

    def test_live_updates_nearby_are_not_looked_up(self):
        self.share(self.TLV)
        self.env["SERVER_COUNTRIES"] = "Germany"
        n = self.lookups
        ch, up = self.share((32.09, 34.79), live=True)          # moved ~1 km
        self.assertEqual(self.lookups, n)
        ch.assert_not_called()
        up.effective_chat.send_message.assert_not_called()

    def test_live_update_to_new_country_moves(self):
        self.share(self.TLV)
        self.env["SERVER_COUNTRIES"] = "Germany"
        ch, up = self.share(self.AMS, live=True)
        ch.assert_called_once_with("Netherlands", "")
        up.effective_chat.send_message.assert_not_called()     # live updates: only the alerts speak

    def test_failed_switch_is_reported(self):
        self.share(self.TLV, change=(False, "❌ Couldn't connect"))
        self.assertIn("Couldn", self.texts()[-1])

    def test_lookup_failure_keeps_vpn(self):
        up = _update(*self.TLV)
        with patch.object(vf, "place_of", return_value={}), \
                patch.object(vpn, "change_location") as ch:
            asyncio.run(vf.on_location(up, self.ctx))
        ch.assert_not_called()
        self.assertIn("couldn't tell", up.effective_chat.send_message.call_args.args[0])

    def test_off_does_nothing(self):
        vf.set_enabled(False)
        ch, up = self.share(self.TLV)
        ch.assert_not_called()
        self.assertIn("off", up.effective_chat.send_message.call_args.args[0])

    def test_not_the_owner(self):
        ch, up = self.share(self.TLV, user=7)
        ch.assert_not_called()
        up.effective_chat.send_message.assert_not_called()

    def test_busy_waits(self):
        with patch.object(vpn, "busy", return_value=True):
            ch, _ = self.share(self.TLV)
        ch.assert_not_called()

    def test_failed_lookup_is_retried_after_a_pause(self):
        up = _update(*self.TLV)
        with patch.object(vf, "place_of", return_value={}):
            asyncio.run(vf.on_location(up, self.ctx))
        self.assertEqual(vf._LAST, {})
        ch, _ = self.share((32.09, 34.79), live=True)        # live update right after: no new request yet
        ch.assert_not_called()
        self.assertEqual(self.lookups, 0)
        vf._FAILED_AT -= vf.RETRY_AFTER + 1                  # a couple of minutes later: looked up again
        ch, _ = self.share((32.09, 34.79), live=True)
        ch.assert_called_once()

    def test_failed_lookup_fresh_share_tries_at_once(self):
        with patch.object(vf, "place_of", return_value={}):
            asyncio.run(vf.on_location(_update(*self.TLV), self.ctx))
        ch, _ = self.share(self.TLV)                         # you shared again yourself: look it up now
        ch.assert_called_once()

    def test_switch_error_is_reported(self):
        with patch.object(vpn, "change_location", side_effect=OSError("read-only")), \
                patch.object(vf, "enabled", return_value=True):
            asyncio.run(vf._switch(self.bot, "Germany", ""))
        self.assertIn("move the VPN (OSError)", self.bot.send_message.call_args.args[1])
        self.assertFalse(vf._MOVING)

    def test_turned_off_during_lookup(self):
        def place_and_turn_off(lat, lon):
            vf.set_enabled(False)
            return {"country": "Germany", "city": "Frankfurt"}
        up = _update(*self.TLV)
        with patch.object(vf, "place_of", side_effect=place_and_turn_off), \
                patch.object(vpn, "change_location") as ch:
            asyncio.run(vf.on_location(up, self.ctx))
        ch.assert_not_called()
        self.assertFalse(vf.enabled())                        # stays off

    def test_second_share_while_moving_waits(self):
        up1, up2 = _update(*self.TLV), _update(*self.TLV)

        async def go():
            await vf.on_location(up1, self.ctx)              # schedules the move
            await vf.on_location(up2, self.ctx)              # before it ran
            while self.tasks:
                await self.tasks.pop(0)
        with patch.object(vf, "place_of", return_value={"country": "Germany", "city": "Frankfurt"}), \
                patch.object(vpn, "change_location", return_value=(True, "ok")) as ch:
            asyncio.run(go())
        ch.assert_called_once()
        self.assertIn("being changed", up2.effective_chat.send_message.call_args.args[0])
        self.assertFalse(vf._MOVING)

    def test_busy_update_is_retried_on_next_update(self):
        with patch.object(vpn, "busy", return_value=True):
            ch, _ = self.share(self.TLV)
        ch.assert_not_called()
        ch, _ = self.share((32.09, 34.79), live=True)        # change finished; next update, 1 km away
        ch.assert_called_once()

    def test_distance(self):
        self.assertAlmostEqual(vf.km(self.TLV, self.AMS), 3290, delta=60)


class ReconnectAlerts(unittest.TestCase):
    LOGS = ("2026-12-10T21:00:05.123456789Z 2026-12-10T23:00:05+02:00 INFO [ip getter] "
            "Public IP address is 5.6.7.8 (Netherlands, North Holland, Amsterdam)\n"
            "2026-12-10T21:10:00.1Z 2026-12-10T23:10:00+02:00 INFO [wireguard] Connecting to 1.2.3.4:51820\n"
            "2026-12-10T21:20:05.5Z 2026-12-10T23:20:05+02:00 INFO [ip getter] "
            "Public IP address is 9.9.9.9 (Germany, Frankfurt, Frankfurt)\n")

    def test_connects_in(self):
        self.assertEqual([ip for _, ip in vpn.connects_in(self.LOGS, [])], ["5.6.7.8", "9.9.9.9"])

    def test_own_changes_are_skipped(self):
        t = vpn.connects_in(self.LOGS, [])[1][0]
        self.assertEqual([ip for _, ip in vpn.connects_in(self.LOGS, [(t - 60, t + 1)])], ["5.6.7.8"])

    def test_dedup(self):
        st, t0, q = {}, 1_000_000.0, vpn.ALERT_QUIET
        self.assertEqual(vpn.reconnect_alert(st, 1, t0, False), 1)           # first one: told at once
        self.assertEqual(vpn.reconnect_alert(st, 2, t0 + q / 3, False), 0)   # within the quiet time
        self.assertEqual(vpn.reconnect_alert(st, 1, t0 + q / 2, False), 0)
        self.assertEqual(vpn.reconnect_alert(st, 0, t0 + q, False), 3)       # then summed in one alert
        self.assertEqual(vpn.reconnect_alert(st, 0, t0 + 9 * q, False), 0)   # nothing new: quiet

    def test_down_lets_the_down_alert_speak(self):
        st = {"rc_pending": 4}
        self.assertEqual(vpn.reconnect_alert(st, 2, 5000.0, True), 0)
        self.assertNotIn("rc_pending", st)

    def test_window_is_open_during_a_change(self):
        vpn._SELF_WINDOWS.clear()
        with vpn._self_action():
            self.assertEqual(vpn._SELF_WINDOWS[-1][1], float("inf"))    # a guard reading now skips it
        self.assertLess(vpn._SELF_WINDOWS[-1][1], float("inf"))
        vpn._SELF_WINDOWS.clear()

    LATER = ("2026-12-10T22:00:05.1Z 2026-12-11T00:00:05+02:00 INFO [ip getter] "
             "Public IP address is 7.7.7.7 (Germany, Frankfurt, Frankfurt)\n")

    def _guard_run(self, deps, runs, logs=None, health=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        st = {"vpn_running": True, "health": "healthy", "vpn": {"ip": "9.9.9.9", "city": "Frankfurt",
              "country": "IL"}, "env_exists": True, "vpn_exists": True, "deps": deps, "home": "1.1.1.1",
              "env": dict(ENV)}
        bot = SimpleNamespace(send_message=AsyncMock())
        ctx = SimpleNamespace(bot=bot, application=None)
        healths = iter(health or [])
        statuses = lambda: dict(st, health=next(healths, "healthy"))
        with patch.object(vpn, "STATE_FILE", os.path.join(tmp.name, "s.json")), \
                patch.object(vpn, "env_exists", return_value=True), \
                patch.object(vpn, "status", side_effect=statuses), \
                patch.object(vpn, "_alert_log", None), \
                patch.object(vpn, "_hermes", None), \
                patch.object(vpn, "_recreate", return_value=(False, "")), \
                patch.object(vpn, "_run", side_effect=AssertionError("a test must not run docker")), \
                patch.object(vpn, "_connect_logs", side_effect=logs or (lambda since: self.LOGS)):
            counts = []
            for _ in range(runs):
                asyncio.run(vpn.guard_job(ctx))
                counts.append([c.args[1] for c in bot.send_message.call_args_list])
        return counts

    def test_guard_sends_one_alert(self):
        sent = self._guard_run({}, 3)
        self.assertEqual(len(sent[0]), 0)                    # first check: only remembers the time
        self.assertEqual(len(sent[1]), 1)
        self.assertIn("reconnected</b> 2 times", sent[1][0])
        self.assertEqual(len(sent[2]), 1)                    # flapping on: still quiet

    def test_dependent_problem_does_not_mute_reconnects(self):
        sent = self._guard_run({"qbittorrent": {"running": True, "attached": False}}, 2)
        self.assertTrue(any("VPN reconnected" in t for t in sent[1]))

    def test_open_download_app_warning_does_not_mute_later_reconnects(self):
        later = iter([self.LOGS, self.LATER])                 # the first check reads nothing
        with patch.object(vpn, "ALERT_QUIET", 0):
            sent = self._guard_run({"qbittorrent": {"running": True, "attached": False}}, 3,
                                   logs=lambda since: next(later))
        new = sent[2][len(sent[1]):]                          # what the third check sent
        self.assertTrue(any("VPN reconnected" in t for t in new))

    def test_line_read_twice_counts_once(self):
        with patch.object(vpn, "ALERT_QUIET", 0):
            sent = self._guard_run({}, 3)                    # every read returns the same two lines
        self.assertIn("reconnected</b> 2 times", sent[1][0])
        self.assertEqual(len(sent[2]), 1)                    # nothing new on the third check

    def test_recovery_with_app_warning_left_is_reported(self):
        later = iter([self.LOGS, self.LOGS, self.LATER])
        with patch.object(vpn, "ALERT_QUIET", 0):
            sent = self._guard_run({"qbittorrent": {"running": True, "attached": False}}, 4,
                                   logs=lambda since: next(later),
                                   health=["unhealthy", "unhealthy", "unhealthy", "healthy"])
        self.assertTrue(any("VPN disconnected" in t for t in sent[2]))
        new = sent[3][len(sent[2]):]                          # VPN healthy again, app warning still open
        self.assertTrue(any("VPN reconnected" in t for t in new))

    def test_failed_log_read_is_read_again(self):
        reads = []

        def logs(since):
            reads.append(since)
            return None if len(reads) == 1 else self.LOGS     # the first read fails
        sent = self._guard_run({}, 3, logs=logs)
        self.assertEqual(len(sent[1]), 0)                    # nothing read, nothing reported…
        self.assertEqual(reads[0], reads[1])                 # …and the same span is read next time
        self.assertTrue(any("VPN reconnected" in t for t in sent[2]))

    def test_bare_city_command_asks_for_a_name(self):
        chat = SimpleNamespace(id=1, send_message=AsyncMock())
        app = SimpleNamespace(create_task=lambda c: (c.close(), self.fail("should not change the VPN")))
        up = SimpleNamespace(effective_chat=chat, effective_user=SimpleNamespace(id=OWNER))
        ctx = SimpleNamespace(args=["city"], application=app, bot=SimpleNamespace(send_chat_action=AsyncMock()))
        with patch.object(vpn, "_is_owner", return_value=True):
            asyncio.run(vpn.vpn_cmd(up, ctx))
        self.assertIn("Which city?", chat.send_message.call_args.args[0])

    def test_second_change_says_it_waits(self):
        chat = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(edit_text=AsyncMock())))
        with patch.object(vpn, "busy", return_value=True), patch.object(vpn, "_main_kb", return_value=None):
            asyncio.run(vpn._do(chat, "Reconnecting", lambda: (True, "ok")))
        first = chat.send_message.call_args_list[0].args[0]
        self.assertIn("Another VPN change is running", first)
        self.assertNotIn("up to", first)

if __name__ == "__main__":
    unittest.main()
