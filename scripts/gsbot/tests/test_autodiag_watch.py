"""autodiag.watch_job across rounds: an unreachable media PC, slow crash loops, alerts that
failed to send, a 🔕 Mute tap made while a check runs, and 🔄 Restart on the right machine."""
import json
import os
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from telegram.error import NetworkError

import media_host

with patch.object(os, "geteuid", return_value=1000, create=True):
    import autodiag


def ctr(name, running=True, restarts=0):
    return {"Name": f"/{name}", "RestartCount": restarts,
            "State": {"Running": running, "Restarting": False, "Status": "running" if running else "exited",
                      "ExitCode": 0 if running else 1, "FinishedAt": ""},
            "HostConfig": {"RestartPolicy": {"Name": "unless-stopped"}}, "Mounts": []}


class LocalTime(unittest.TestCase):
    def test_when_it_stopped_is_on_the_pis_clock(self):
        c = ctr("sonarr", running=False)
        c["State"]["FinishedAt"] = "2027-07-01T21:30:00.123456789Z"
        with patch.dict(os.environ, {"TZ": "Etc/UTC"}), patch.object(autodiag, "container_logs", return_value=""):
            time.tzset()
            d = autodiag.diagnose_container(c, set(), False)
        time.tzset()
        self.assertIn("stopped 2027-07-02 00:30:00", d["evidence"][0])


class Rounds(unittest.IsolatedAsyncioTestCase):
    """watch_job with its state in a real file, the bot faked and Docker / drives patched."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.patches = [
            patch.object(autodiag, "STATE_FILE", os.path.join(self.dir, "autodiag_state.json")),
            patch.object(autodiag, "_hermes", None),
            patch.object(autodiag, "_alert_log", None),
            patch.object(autodiag, "OWNER_ID", 1),
            patch.object(autodiag, "container_logs", return_value=""),
            patch.object(media_host, "HOST", "gsbot-media"),
            patch.object(media_host, "CONTAINERS", {"sonarr"}),
        ]
        for p in self.patches:
            p.start()
        autodiag.invalidate()
        self.bot = SimpleNamespace(send_message=AsyncMock())
        self.ctx = SimpleNamespace(application=Mock(), bot=self.bot)

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        autodiag.invalidate()

    def write(self, state):
        with open(autodiag.STATE_FILE, "w") as f:
            json.dump(state, f)

    def sent(self):
        return [c.args[1] for c in self.bot.send_message.await_args_list]

    async def round(self, pi=(), media=(), media_up=True, drives_up=True):
        def host_inspect(label, argv):
            if label == "media PC":
                if not media_up:
                    raise RuntimeError("Could not query Docker on media PC: ssh: connect timed out")
                return list(media)
            return list(pi)
        autodiag.invalidate()
        with patch.object(autodiag, "_host_inspect", side_effect=host_inspect), \
             patch.object(media_host, "read_file", return_value="" if drives_up else None):
            await autodiag.watch_job(self.ctx)


class UnreachableMediaPc(Rounds):
    async def test_open_incidents_stay_open_and_counts_are_kept(self):
        down = time.time() - 600
        self.write({"incidents": {"ctr:sonarr": {"since": down, "count": 5, "notified": down},
                                  "mnt:/storage": {"since": down, "count": 5, "notified": down}},
                    "restarts": {"sonarr": 7}})
        await self.round(media_up=False, drives_up=False)
        self.assertFalse([t for t in self.sent() if "Fixed" in t], self.sent())
        st = autodiag._load()
        self.assertIn("ctr:sonarr", st["incidents"])
        self.assertIn("mnt:/storage", st["incidents"])
        self.assertIn("sonarr", st["restarts"])

    async def test_pi_containers_are_still_checked(self):
        problems, *_ = await self._checks()
        keys = {p["key"] for p in problems}
        self.assertIn("ctr:portainer", keys)
        self.assertIn("host:media PC", keys)

    async def _checks(self):
        def host_inspect(label, argv):
            if label == "media PC":
                raise RuntimeError("Could not query Docker on media PC: ssh: connect timed out")
            return [ctr("portainer", running=False)]
        with patch.object(autodiag, "_host_inspect", side_effect=host_inspect), \
             patch.object(media_host, "read_file", return_value=None):
            return autodiag.run_checks({})

    async def test_pi_incident_still_closes_while_media_pc_is_down(self):
        down = time.time() - 600
        self.write({"incidents": {"ctr:portainer": {"since": down, "count": 5, "notified": down}}})
        await self.round(pi=[ctr("portainer")], media_up=False)
        self.assertTrue([t for t in self.sent() if "Fixed" in t and "portainer" in t], self.sent())


class SlowCrashLoop(Rounds):
    async def test_one_or_two_restarts_a_minute_is_reported(self):
        # runs ~40 s, crashes, restarts: 18 restarts in 12 checks, running at every check
        n = 0
        for i in range(12):
            n += 1 if i % 2 == 0 else 2
            await self.round(pi=[ctr("crashy", restarts=n)])
        self.assertTrue([t for t in self.sent() if "crash-looping" in t and "crashy" in t], self.sent())

    async def test_fast_loop_still_counts_from_one_check(self):
        problems, counts, _, _ = await self._checks(6, {"crashy": 4})   # the old format: one number each
        self.assertEqual([p["key"] for p in problems], ["ctr:crashy"])

    async def test_one_restart_then_steady_is_not_a_loop(self):
        for n in (0, 1, 1, 1, 1, 1, 1):
            await self.round(pi=[ctr("steady", restarts=n)])
        self.assertEqual(self.sent(), [])

    async def _checks(self, restarts, prev):
        pi_only = lambda label, argv: [ctr("crashy", restarts=restarts)] if label == "Pi" else []
        with patch.object(autodiag, "_host_inspect", side_effect=pi_only), \
             patch.object(media_host, "read_file", return_value=""):
            return autodiag.run_checks(prev)


class UndeliveredAlert(Rounds):
    async def test_failed_send_is_retried_next_check(self):
        self.write({"incidents": {"ctr:portainer": {"since": time.time() - 120, "count": 1, "notified": 0}}})
        self.bot.send_message.side_effect = [NetworkError("timed out"), None]
        await self.round(pi=[ctr("portainer", running=False)])
        self.assertFalse(autodiag._load()["incidents"]["ctr:portainer"]["notified"])
        await self.round(pi=[ctr("portainer", running=False)])
        self.assertEqual(self.bot.send_message.await_count, 2)
        self.assertTrue(autodiag._load()["incidents"]["ctr:portainer"]["notified"])

    async def test_no_fixed_for_an_alert_never_delivered(self):
        self.write({"incidents": {"ctr:portainer": {"since": time.time() - 120, "count": 1, "notified": 0}}})
        self.bot.send_message.side_effect = [NetworkError("timed out"), None]
        await self.round(pi=[ctr("portainer", running=False)])
        await self.round(pi=[ctr("portainer")])
        self.assertEqual(self.bot.send_message.await_count, 1)

    async def test_send_says_whether_it_was_delivered(self):
        self.assertTrue(await autodiag._send(self.bot, "hi"))
        self.bot.send_message.side_effect = NetworkError("down")
        self.assertFalse(await autodiag._send(self.bot, "hi"))


class MuteDuringCheck(Rounds):
    async def test_mute_tap_made_while_checking_is_kept(self):
        self.write({"incidents": {}})
        until = time.time() + 86400

        def host_inspect(label, argv):
            st = autodiag._load()            # what the 🔕 Mute button does, meanwhile
            st.setdefault("muted", {})["ctr:sonarr"] = until
            autodiag._save(st)
            return []
        autodiag.invalidate()
        with patch.object(autodiag, "_host_inspect", side_effect=host_inspect), \
             patch.object(media_host, "read_file", return_value=""):
            await autodiag.watch_job(self.ctx)
        self.assertEqual(autodiag._load().get("muted", {}).get("ctr:sonarr"), until)


class RestartOnTheRightMachine(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.patches = [patch.object(media_host, "HOST", "gsbot-media"),
                        patch.object(media_host, "CONTAINERS", {"cloudflared"}),
                        patch.object(autodiag.time, "sleep")]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()

    def argvs(self, *args, **kw):
        with patch.object(autodiag, "_run", return_value=(0, "true")) as run:
            autodiag.restart_container(*args, **kw)
        return [c.args[0] for c in run.call_args_list]

    def test_media_flag_picks_the_machine(self):
        ssh = ["docker", "-H", "ssh://gsbot-media"]
        self.assertTrue(all(a[:3] == ssh for a in self.argvs("portainer", media=True)))
        self.assertTrue(all(a[:2] == ["docker", "restart"] or a[:2] == ["docker", "inspect"]
                            for a in self.argvs("cloudflared", media=False)))

    def test_default_still_goes_by_the_name(self):
        self.assertEqual(self.argvs("cloudflared")[0][:3], ["docker", "-H", "ssh://gsbot-media"])
        self.assertEqual(self.argvs("portainer")[0][:2], ["docker", "restart"])

    async def test_button_passes_its_host(self):
        import logs_view as lv
        for data, media in (("dk:R:media:portainer", True), ("dk:R:pi:cloudflared", False)):
            host = data.split(":")[2]
            q = MagicMock()
            q.data = data
            q.answer = AsyncMock()
            q.edit_message_text = AsyncMock()
            q.message.reply_text = AsyncMock()
            u = MagicMock()
            u.callback_query = q
            u.effective_user.id = lv.OWNER_ID or 1
            c = {"name": data.split(":")[3], "status": "Up", "up": True, "host": host}
            with patch.object(lv, "find", return_value=c), \
                 patch.object(lv, "log_screen", return_value=("log", None)), \
                 patch.object(autodiag, "restart_container", return_value=(True, "ok")) as rs:
                await lv.on_callback(u, MagicMock())
            rs.assert_called_once_with(c["name"], media=media)


if __name__ == "__main__":
    unittest.main()
