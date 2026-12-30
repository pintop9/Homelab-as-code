"""🚦 Down / back-up messages (availability_alerts.py): one message after N failed checks in a
row, one when it's back, nothing in between; single containers left to auto-diagnose; messages
kept while Telegram can't be reached."""
import os
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import availability_alerts as aa


def r(name, state="up", group="pi", detail=""):
    return {"group": group, "name": name, "state": state, "detail": detail, "ms": None}


class Step(unittest.TestCase):
    def test_down_needs_two_checks_then_one_message_then_back(self):
        st, t = {}, 1000.0
        self.assertEqual(aa.step(st, [r("Sonarr", "down", detail="refused")], t, 2), [])
        ev = aa.step(st, [r("Sonarr", "down", detail="refused")], t + 120, 2)
        self.assertEqual([(e["kind"], e["name"], e["since"]) for e in ev], [("down", "Sonarr", t)])
        for i in range(5):                                       # still down: no repeats
            self.assertEqual(aa.step(st, [r("Sonarr", "down")], t + 240 + i * 120, 2), [])
        ev = aa.step(st, [r("Sonarr")], t + 1200, 2)
        self.assertEqual([(e["kind"], e["since"]) for e in ev], [("up", t)])
        self.assertEqual(st["services"], {})

    def test_one_failed_check_is_forgotten(self):
        st = {}
        aa.step(st, [r("Radarr", "down")], 0, 2)
        self.assertEqual(aa.step(st, [r("Radarr")], 120, 2), [])     # no "back" for a blip nobody heard of
        self.assertEqual(aa.step(st, [r("Radarr", "down")], 240, 2), [])

    def test_warn_and_paused_dont_alert(self):
        st = {}
        for t in range(5):
            self.assertEqual(aa.step(st, [r("Plex", "warn"), r("x", "paused", "docker")], t, 2), [])

    def test_confirm_one(self):
        self.assertEqual(aa.step({}, [r("A", "down")], 0, 1)[0]["kind"], "down")

    def test_reported_service_that_disappears_is_closed(self):
        st = {}
        aa.step(st, [r("Offsite box (SSH)", "down", "offsite")], 0, 1)
        ev = aa.step(st, [], 60, 1)
        self.assertEqual([(e["kind"], e["name"], e["group"]) for e in ev],
                         [("gone", "Offsite box (SSH)", "offsite")])

    def test_state_survives_a_file_round_trip(self):
        path = os.path.join(tempfile.mkdtemp(), "avail_alert_state.json")
        st = {}
        aa.step(st, [r("Jackett", "down")], 0, 2)
        aa.save_state(st, path)
        st = aa.load_state(path)
        self.assertEqual(aa.step(st, [r("Jackett", "down")], 120, 2)[0]["kind"], "down")
        self.assertEqual(aa.load_state(path + ".missing"), {})


class Watched(unittest.TestCase):
    RESULTS = [r("sonarr", "down", "docker"), r("Docker on the Pi", "down", "docker"),
               r("media PC · plex", "down", "docker"), r("Sonarr", "down"), r("TMDb", "down", "internet")]

    def test_containers_left_to_autodiag(self):
        names = [x["name"] for x in aa.watched(self.RESULTS, containers_too=False, skip=set())]
        self.assertEqual(names, ["Docker on the Pi", "Sonarr", "TMDb"])

    def test_containers_alert_here_when_autodiag_is_off(self):
        with patch.dict(os.environ, {"AUTODIAG_INTERVAL": "0", "AVAIL_ALERT_SKIP": ""}):
            names = [x["name"] for x in aa.watched(self.RESULTS)]
        self.assertIn("sonarr", names)
        self.assertIn("media PC · plex", names)

    def test_skip_list(self):
        names = [x["name"] for x in aa.watched(self.RESULTS, containers_too=True, skip={"tmdb", "plex"})]
        self.assertNotIn("TMDb", names)
        self.assertNotIn("media PC · plex", names)


class Render(unittest.TestCase):
    def test_down_message(self):
        ev = [{"kind": "down", "key": "pi:Sonarr", "group": "pi", "name": "Sonarr", "detail": "refused <x>",
               "since": 0, "ts": 120}]
        text, summary = aa.render(ev, now=120)
        self.assertIn("Not answering", text)
        self.assertIn("refused &lt;x&gt;", text)
        self.assertEqual(summary, "down: Sonarr")

    def test_back_message_says_how_long(self):
        ev = [{"kind": "up", "key": "k", "group": "pi", "name": "Sonarr", "detail": "", "since": 0, "ts": 3900}]
        text, _ = aa.render(ev, now=3900)
        self.assertIn("Back up", text)
        self.assertIn("was down 1 h 5 min", text)

    def test_down_and_back_while_unsent_becomes_one_line(self):
        ev = [{"kind": "down", "key": "k", "group": "internet", "name": "GitHub", "detail": "no answer",
               "since": 0, "ts": 120},
              {"kind": "up", "key": "k", "group": "internet", "name": "GitHub", "detail": "", "since": 0,
               "ts": 900},
              {"kind": "down", "key": "j", "group": "offsite", "name": "Offsite box (SSH)", "detail": "",
               "since": 600, "ts": 720}]
        text, summary = aa.render(ev, now=900)
        self.assertIn("Services changed", text)
        self.assertIn("↕️", text)
        self.assertEqual(text.count("GitHub"), 1)
        self.assertIn("was down: GitHub", summary)

    def test_pc_has_its_own_alert_type(self):
        self.assertEqual(aa.alert_type_for({"group": "pc"}), "pc_down")
        self.assertEqual(aa.alert_type_for({"group": "internet"}), "service_down")

    def test_telegram_reachable(self):
        self.assertFalse(aa.telegram_reachable([r("Telegram", "down", "internet")]))
        self.assertTrue(aa.telegram_reachable([r("GitHub", "down", "internet")]))

    def test_interval_bounds(self):
        with patch.dict(os.environ, {"AVAIL_ALERT_INTERVAL": "5"}):
            self.assertEqual(aa.interval_s(), 60)
        with patch.dict(os.environ, {"AVAIL_ALERT_INTERVAL": "0"}):
            self.assertEqual(aa.interval_s(), 0)
        with patch.dict(os.environ, {"AVAIL_ALERT_INTERVAL": "junk"}):
            self.assertEqual(aa.interval_s(), 120)


class Job(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        import gsbot2
        self.g = gsbot2
        self.path = os.path.join(tempfile.mkdtemp(), "avail_alert_state.json")
        p = patch.object(aa, "STATE_FILE", self.path)
        p.start()
        self.addCleanup(p.stop)
        for name, value in (("subscribers_for", lambda t: [42]), ("log_recent_alert", lambda *a: None),
                            ("_alert_log", None), ("list_containers", lambda: [])):
            q = patch.object(gsbot2, name, value)
            q.start()
            self.addCleanup(q.stop)
        e = patch.dict(os.environ, {"AUTODIAG_INTERVAL": "60", "AVAIL_ALERT_SKIP": ""})
        e.start()
        self.addCleanup(e.stop)
        self.ctx = MagicMock()
        self.ctx.bot.send_message = AsyncMock()

    async def _round(self, results):
        with patch("availability.check_all", return_value=(results, [])):
            await self.g.availability_alert_job(self.ctx)

    async def test_one_message_down_and_one_back(self):
        down = [r("Telegram", group="internet"), r("Sonarr", "down"), r("Hermes", "down", "pc")]
        await self._round(down)
        self.ctx.bot.send_message.assert_not_called()
        await self._round(down)
        self.assertEqual(self.ctx.bot.send_message.await_count, 2)      # services + PC, one each
        await self._round(down)
        self.assertEqual(self.ctx.bot.send_message.await_count, 2)      # no repeats
        await self._round([r("Telegram", group="internet"), r("Sonarr"), r("Hermes", group="pc")])
        self.assertEqual(self.ctx.bot.send_message.await_count, 4)
        self.assertIn("Back up", self.ctx.bot.send_message.await_args.args[1])

    async def test_held_while_telegram_is_down(self):
        from telegram.error import NetworkError
        offline = [r("Telegram", "down", "internet"), r("GitHub", "down", "internet")]
        await self._round(offline)
        await self._round(offline)
        self.ctx.bot.send_message.assert_not_called()                    # Telegram check failed: wait
        self.assertEqual(len(aa.load_state(self.path)["pending"]), 2)
        self.ctx.bot.send_message.side_effect = NetworkError("down")
        online = [r("Telegram", group="internet"), r("GitHub", group="internet")]
        await self._round(online)                                        # send fails: kept
        self.assertEqual(len(aa.load_state(self.path)["pending"]), 4)
        self.ctx.bot.send_message.side_effect = None
        await self._round(online)
        self.assertEqual(aa.load_state(self.path)["pending"], [])
        text = self.ctx.bot.send_message.await_args.args[1]
        self.assertIn("↕️", text)
        self.assertEqual(text.count("GitHub"), 1)

    async def test_no_resend_to_a_chat_that_got_it(self):
        from telegram.error import NetworkError
        g = self.g
        sent = []

        async def send(chat_id, text, **kw):
            if chat_id == 7:
                raise NetworkError("flaky")
            sent.append(chat_id)

        self.ctx.bot.send_message = AsyncMock(side_effect=send)
        with patch.object(g, "subscribers_for", lambda t: [42, 7]):
            down = [r("Telegram", group="internet"), r("Sonarr", "down")]
            await self._round(down)
            await self._round(down)
            await self._round(down)
        self.assertEqual(sent, [42])                                     # once, not again next round
        self.assertEqual(aa.load_state(self.path)["pending"], [])

    async def test_alert_types_are_subscriptions(self):
        self.assertTrue(self.g.ALERT_TYPES["service_down"]["default"])
        self.assertTrue(self.g.ALERT_TYPES["pc_down"]["default"])


if __name__ == "__main__":
    unittest.main()
