"""/docker (/logs): every container's log, and the tidier 🍓 Pi health menu."""
import unittest

import logs_view as lv
import menu


class PureHelperTests(unittest.TestCase):
    def test_parse_ps_keeps_good_names_and_reads_state(self):
        raw = "sonarr|Up 3 days\nplex|Exited (137) 2 hours ago\n-oProxy|Up 1 hour\n\nbad name|Up\n"
        got = lv.parse_ps(raw, "pi")
        self.assertEqual([(c["name"], c["up"], c["host"]) for c in got],
                         [("sonarr", True, "pi"), ("plex", False, "pi")])

    def test_stopped_containers_come_first(self):
        cs = [{"name": "b", "up": True}, {"name": "a", "up": True}, {"name": "z", "up": False}]
        self.assertEqual([c["name"] for c in lv.order(cs)], ["z", "a", "b"])

    def test_errors_only(self):
        log = "started\nERROR: db locked\nall good\nWarning: slow disk\nfailed to connect\n"
        self.assertEqual(lv.errors_only(log).splitlines(),
                         ["ERROR: db locked", "Warning: slow disk", "failed to connect"])

    def test_fit_tail_keeps_the_newest_whole_lines(self):
        log = "\n".join(f"line {i:04d}" for i in range(2000))
        shown, cut = lv.fit_tail(log, 500)
        self.assertTrue(cut)
        self.assertLessEqual(len(shown), 500)
        self.assertTrue(shown.endswith("line 1999"))
        self.assertTrue(shown.startswith("line "))
        self.assertEqual(lv.fit_tail("short", 500), ("short", False))

    def test_button_data_fits_telegram_for_the_longest_name(self):
        name = "a" * 53
        self.assertTrue(lv.NAME_OK.match(name))
        self.assertFalse(lv.NAME_OK.match("a" * 54))
        for action in ("c", "h", "x", "f", "a", "r", "R", "o", "q", "n"):
            self.assertLessEqual(len(lv.cb(action, "media", name).encode()), 64)
        self.assertEqual(lv.parse_cb(lv.cb("c", "media", "my.app-1")), ("c", "media", "my.app-1"))
        self.assertEqual(lv.parse_cb("dk:L"), ("L", "", ""))

    def test_find_refuses_names_docker_never_listed(self):
        self.assertIsNone(lv.find("pi", "x; rm -rf /"))
        self.assertIsNone(lv.find("elsewhere", "plex"))

    def test_render_sweep_groups_per_container(self):
        report = {"hours": 24, "containers": 15, "findings": [
            {"level": "PROBLEM", "where": "plex", "what": "restart loop (keeps crashing)", "detail": ""},
            {"level": "WARNING", "where": "plex", "what": "log error x12", "detail": "database is <locked>"},
            {"level": "WARNING", "where": "sonarr", "what": "log error x3", "detail": "timeout"},
        ]}
        text = lv.render_sweep(report)
        self.assertIn("<b>plex</b>", text)
        self.assertIn("🔴 restart loop", text)
        self.assertIn("&lt;locked&gt;", text)
        self.assertIn("<b>sonarr</b>", text)
        self.assertIn("Nothing found", lv.render_sweep({"hours": 24, "containers": 3, "findings": []}))


class PiHealthMenuTests(unittest.TestCase):
    def _pi_labels(self):
        items = next(items for sid, _, items in menu.SECTIONS if sid == "pi")
        return [it[0] for it in items]

    def test_pi_health_first_screen_is_short(self):
        self.assertEqual(self._pi_labels(), ["sts", "dk", "diag", "fix", "bug", "old"])

    def test_docker_is_on_the_home_screen(self):
        data = [b.callback_data for row in menu.home_keyboard({}).inline_keyboard for b in row]
        self.assertIn("mn:r:dk", data)

    def test_status_duplicates_have_no_button_but_stay_typed_commands(self):
        shown = [b.callback_data for row in menu.section_keyboard("pi").inline_keyboard for b in row]
        shown += [b.callback_data for row in menu.more_keyboard().inline_keyboard for b in row]
        for item in ("svc", "mnt", "tmp"):
            self.assertNotIn(f"mn:r:{item}", shown)
        cmds = {c.command for c in menu.bot_commands()}
        self.assertTrue({"services", "mounts", "temps", "docker", "top", "ghr"} <= cmds)

    def test_more_tools_holds_the_rest_once(self):
        more = [b.callback_data for row in menu.more_keyboard().inline_keyboard for b in row]
        for it in menu.MORE_TOOLS:
            self.assertEqual(more.count(f"mn:r:{it[0]}"), 1)
        self.assertFalse(set(self._pi_labels()) & {it[0] for it in menu.MORE_TOOLS})

    def test_every_item_id_is_unique(self):
        ids = [it[0] for it in menu.ALL_ITEMS]
        self.assertEqual(len(ids), len(set(ids)))


if __name__ == "__main__":
    unittest.main()
