"""Buttons under a 🔴 service-down message (availability_alerts.py): 📜 log and 🔁 Restart for a
container (the 🐳 Docker screens, logs_view.py), 🔄 Check again for anything else; and the
log / restart screens opening as new messages so the alert stays as it was."""
import os
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import availability_alerts as aa
import logs_view as lv


def down(name, group="pi", detail=""):
    return {"kind": "down", "key": f"{group}:{name}", "group": group, "name": name,
            "detail": detail, "since": 0, "ts": 120}


def datas(rows):
    return [[d for _label, d in row] for row in rows]


class Rows(unittest.TestCase):
    def test_container_app_gets_log_and_restart(self):
        rows = aa.button_rows([down("Sonarr")], {"sonarr", "plex"})
        self.assertEqual(datas(rows), [["dk:o:pi:sonarr", "dk:q:pi:sonarr"]])
        self.assertIn("sonarr", rows[0][0][0])

    def test_app_reached_by_url_only_gets_check_again(self):
        rows = aa.button_rows([down("Plex")], {"sonarr"})           # plex's container isn't on the Pi
        self.assertEqual(datas(rows), [["va:k:pi:Plex"]])

    def test_pihole_maps_to_its_container(self):
        self.assertEqual(aa.container_for(down("Pi-hole (DNS)"), {"pihole"}), ("pi", "pihole"))

    def test_docker_containers_local_and_on_the_media_pc(self):
        self.assertEqual(aa.container_for(down("radarr", "docker"), set()), ("pi", "radarr"))
        self.assertEqual(aa.container_for(down("media PC · plex", "docker"), set()), ("media", "plex"))
        self.assertEqual(aa.container_for(down("Pi · sonarr", "docker"), set()), ("pi", "sonarr"))
        self.assertIsNone(aa.container_for(down("Elsewhere · x", "docker"), set()))
        self.assertIsNone(aa.container_for(down("bad name; rm", "docker"), set()))

    def test_docker_as_a_whole_and_other_groups_get_check_again(self):
        ev = [down("Docker on the Pi", "docker"), down("Offsite box (SSH)", "offsite"),
              down("GitHub", "internet"), down("Media PC (SSH)", "pc")]
        self.assertEqual(datas(aa.button_rows(ev, set())),
                         [["va:k:docker:Docker on the Pi"], ["va:k:offsite:Offsite box (SSH)"],
                          ["va:k:internet:GitHub"], ["va:k:pc:Media PC (SSH)"]])

    def test_only_services_still_down(self):
        ev = [down("GitHub", "internet"),
              {"kind": "up", "key": "internet:GitHub", "group": "internet", "name": "GitHub",
               "detail": "", "since": 0, "ts": 300},                     # came back before it was sent
              {"kind": "up", "key": "pi:Radarr", "group": "pi", "name": "Radarr", "detail": "",
               "since": 0, "ts": 300}]
        self.assertEqual(aa.button_rows(ev, {"radarr"}), [])
        self.assertIsNone(aa.keyboard(ev, {"radarr"}))

    def test_one_row_per_container_even_from_two_checks(self):
        rows = aa.button_rows([down("Sonarr"), down("sonarr", "docker")], {"sonarr"})
        self.assertEqual(len(rows), 1)

    def test_rows_are_capped(self):
        ev = [down(f"Site {i}", "internet") for i in range(9)]
        rows = aa.button_rows(ev, set(), max_rows=6)
        self.assertEqual(len(rows), 6)
        self.assertEqual(rows[-1], [("🚦 All services (+4 more)", "mn:r:svc")])
        self.assertEqual(len(aa.button_rows(ev[:6], set(), max_rows=6)), 6)  # exactly the cap: no overflow row

    def test_every_button_fits_telegram(self):
        ev = [down("x" * 70, "internet"), down("a" * 53, "docker"), down("media PC · " + "b" * 53, "docker")]
        for row in aa.button_rows(ev, set()):
            for _label, data in row:
                self.assertLessEqual(len(data.encode()), 64)
        self.assertEqual(len(aa.button_rows(ev, set())), 2)                 # the 70-char name has no button

    def test_callback_round_trip_keeps_colons_in_names(self):
        self.assertEqual(aa.parse_check_cb(aa.check_cb("k", "pc", "Hermes: status")), ("k", "pc", "Hermes: status"))
        self.assertEqual(aa.parse_check_cb("va:k"), ("k", "", ""))

    def test_kometa_never_gets_here(self):
        # kometa and scheduled containers are left out by availability.check_all, so step() never
        # sees them; the buttons only follow the events
        with patch.dict(os.environ, {"CONTAINER_SCHEDULE": "kometa=02:50-07:00"}):
            import availability
            self.assertIn("kometa", availability.skipped_names())


class CheckAgainText(unittest.TestCase):
    R = [{"group": "offsite", "name": "Offsite box (SSH)", "state": "up", "detail": "", "ms": 42},
         {"group": "internet", "name": "GitHub", "state": "down", "detail": "no answer <4 s>", "ms": None},
         {"group": "pi", "name": "Plex", "state": "warn", "detail": "answers, but with error 503", "ms": 9}]

    def test_states(self):
        self.assertIn("🟢 <b>Offsite box (SSH)</b> answers now (42 ms)", aa.check_again_text("offsite", "Offsite box (SSH)", self.R, 0))
        self.assertIn("🔴 <b>GitHub</b> still not answering: no answer &lt;4 s&gt;", aa.check_again_text("internet", "GitHub", self.R, 0))
        self.assertIn("🟠", aa.check_again_text("pi", "Plex", self.R, 0))
        self.assertIn("isn't checked any more", aa.check_again_text("pc", "Hermes", self.R, 0))


class CheckAgainHandler(unittest.IsolatedAsyncioTestCase):
    def _update(self, data):
        q = MagicMock()
        q.data = data
        q.answer = AsyncMock()
        q.edit_message_text = AsyncMock()
        q.message.reply_text = AsyncMock()
        u = MagicMock()
        u.callback_query = q
        return u, q

    async def test_answers_in_a_new_message_and_updates_that_one(self):
        results = [{"group": "offsite", "name": "Offsite box (SSH)", "state": "up", "detail": "", "ms": 5}]
        with patch.dict(aa.API, {"list_containers": lambda: []}), \
                patch("availability.check_all", return_value=(results, [])) as chk:
            u, q = self._update("va:k:offsite:Offsite box (SSH)")
            await aa.on_callback(u, MagicMock())
            q.edit_message_text.assert_not_called()                       # the alert isn't touched
            text = q.message.reply_text.await_args.args[0]
            self.assertIn("answers now", text)
            kb = q.message.reply_text.await_args.kwargs["reply_markup"]
            self.assertEqual(kb.inline_keyboard[0][0].callback_data, "va:e:offsite:Offsite box (SSH)")
            u, q = self._update("va:e:offsite:Offsite box (SSH)")
            await aa.on_callback(u, MagicMock())
            q.edit_message_text.assert_awaited_once()
            q.message.reply_text.assert_not_called()
            self.assertEqual(chk.call_count, 2)

    async def test_unknown_button(self):
        u, q = self._update("va:zz")
        await aa.on_callback(u, MagicMock())
        q.message.reply_text.assert_not_called()


class LogViewFromAlert(unittest.IsolatedAsyncioTestCase):
    C = {"name": "sonarr", "status": "Exited (1) 2 minutes ago", "up": False, "host": "pi"}

    def _update(self, data):
        q = MagicMock()
        q.data = data
        q.answer = AsyncMock()
        q.edit_message_text = AsyncMock()
        q.message.reply_text = AsyncMock()
        u = MagicMock()
        u.callback_query = q
        u.effective_user.id = lv.OWNER_ID or 1
        return u, q

    async def test_log_opens_as_a_new_message(self):
        with patch.object(lv, "find", return_value=self.C), patch.object(lv, "read_logs", return_value="boom"):
            u, q = self._update("dk:o:pi:sonarr")
            await lv.on_callback(u, MagicMock())
        q.edit_message_text.assert_not_called()
        self.assertIn("boom", q.message.reply_text.await_args.args[0])

    async def test_restart_asks_first_in_a_new_message(self):
        with patch.object(lv, "find", return_value=self.C):
            u, q = self._update("dk:q:pi:sonarr")
            await lv.on_callback(u, MagicMock())
        q.edit_message_text.assert_not_called()
        kb = q.message.reply_text.await_args.kwargs["reply_markup"]
        self.assertEqual([b.callback_data for b in kb.inline_keyboard[0]], ["dk:R:pi:sonarr", "dk:n:pi:sonarr"])

    async def test_cancel_restarts_nothing(self):
        import autodiag
        with patch.object(autodiag, "restart_container") as rs:
            u, q = self._update("dk:n:pi:sonarr")
            await lv.on_callback(u, MagicMock())
        rs.assert_not_called()
        self.assertIn("not restarted", q.edit_message_text.await_args.args[0])

    async def test_gone_container_leaves_the_alert_alone(self):
        with patch.object(lv, "find", return_value=None):
            u, q = self._update("dk:o:pi:sonarr")
            await lv.on_callback(u, MagicMock())
        q.edit_message_text.assert_not_called()
        q.message.reply_text.assert_not_called()


class JobSendsButtons(unittest.IsolatedAsyncioTestCase):
    async def test_down_message_carries_the_buttons(self):
        import gsbot2
        path = os.path.join(tempfile.mkdtemp(), "avail_alert_state.json")
        ctx = MagicMock()
        ctx.bot.send_message = AsyncMock()
        containers = [{"name": "sonarr", "host_id": "pi", "status": "Exited (1)"}]
        results = [{"group": "internet", "name": "Telegram", "state": "up", "detail": "", "ms": 1},
                   {"group": "pi", "name": "Sonarr", "state": "down", "detail": "refused", "ms": None},
                   {"group": "offsite", "name": "Offsite box (SSH)", "state": "down", "detail": "", "ms": None}]
        with patch.object(aa, "STATE_FILE", path), \
                patch.object(gsbot2, "subscribers_for", lambda t: [42]), \
                patch.object(gsbot2, "log_recent_alert", lambda *a: None), \
                patch.object(gsbot2, "_alert_log", None), \
                patch.object(gsbot2, "list_containers", lambda: containers), \
                patch.dict(os.environ, {"AUTODIAG_INTERVAL": "60", "AVAIL_ALERT_SKIP": ""}), \
                patch("availability.check_all", return_value=(results, [])):
            await gsbot2.availability_alert_job(ctx)
            await gsbot2.availability_alert_job(ctx)
        kb = ctx.bot.send_message.await_args.kwargs["reply_markup"]
        self.assertEqual([[b.callback_data for b in row] for row in kb.inline_keyboard],
                         [["dk:o:pi:sonarr", "dk:q:pi:sonarr"], ["va:k:offsite:Offsite box (SSH)"]])


if __name__ == "__main__":
    unittest.main()
