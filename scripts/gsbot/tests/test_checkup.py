"""The daily check-up message: what it picks from the check-up's findings, and when it stays quiet."""
import asyncio
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

import checkup


def f(where, what, detail="", level="WARNING"):
    return {"level": level, "where": where, "what": what, "detail": detail}


NIGHT = [
    f("docker-stats", "restarted 25 times", "running since 2026-12-18T21:20:00"),
    f("gluetun", "log error x1401", "2026-12-24T07:22:42+02:00 WARN [vpn] restarting VPN because it failed: lookup cloudflare.com: i/o timeout"),
    f("gluetun", "log error x821", "2026-12-24T07:22:48+02:00 WARN [vpn] restarting VPN because it failed: lookup github.com: i/o timeout"),
    f("system journal", "error x44", "Failed to start pi-ci-switch.service - CI switch"),
    f("bazarr", "log error x2", "ERROR (check_update:40) - Error trying to get releases from Github. Connection Error."),
    f("sonarr", "log error x119", "[Error] DownloadedEpisodesImportService: Import failed, path does not exist"),
    f("/storage/shows", "pool not readable (drive gone or mergerfs hung)", "ls exit 2", level="PROBLEM"),
]
UPLINK = f("uplink", "incident 24 Dec 05:10–11:17 (6 h 7 min): no internet (the router answers)",
           "timeouts and connection errors logged in that time are the line's, not each app's")


class Choosing(unittest.TestCase):
    def test_small_log_noise_is_left_out_but_restarts_and_failed_starts_never_are(self):
        c = checkup.choose(NIGHT, set())
        where = [x["where"] for x in c["new"]]
        self.assertNotIn("bazarr", where)                      # twice in a day
        self.assertIn("docker-stats", where)                   # a restart has no count: always shown
        self.assertIn("system journal", where)
        self.assertEqual(c["new"][0]["level"], "PROBLEM")      # problems first

    def test_a_service_that_failed_to_start_once_is_told(self):
        once = [f("system journal", "error x1", "Failed to start whatsapp-bot.service - WhatsApp translator bot"),
                f("system journal", "error x3", "ERROR : Attempt 2/3 failed with 1 errors and: object not found"),
                f("kernel", "error x2", "Out of memory: Killed process 802820 (ffmpeg)")]
        shown = [x["detail"][:16] for x in checkup.choose(once, set())["new"]]
        self.assertIn("Failed to start ", shown)
        self.assertIn("Out of memory: K", shown)
        self.assertEqual(len(shown), 2)                        # the retry line, seen three times, is still noise

    def test_what_yesterday_showed_is_not_new_today(self):
        seen = {checkup.key_of(x) for x in NIGHT}
        tomorrow = [dict(x, what=x["what"].replace("x1401", "x1733")) for x in NIGHT]      # same trouble, new count
        c = checkup.choose(tomorrow, seen)
        self.assertEqual(c["new"], [])
        self.assertTrue(checkup.worth_sending(c))              # the pool problem is still there
        self.assertFalse(checkup.worth_sending(checkup.choose([x for x in tomorrow if x["level"] != "PROBLEM"], seen)))

    def test_same_trouble_with_other_numbers_and_ids_has_the_same_key(self):
        a = f("jellyfin", "log error x15", "[22:40:09.023] [ERR] [28] Error processing request. URL GET /Items/6ccdd334a9178fd809fb5b0ab62861df/Images")
        b = f("jellyfin", "log error x3", "[09:01:55.400] [ERR] [7] Error processing request. URL GET /Items/00aa11bb22cc33dd44ee55ff66778899/Images")
        self.assertEqual(checkup.key_of(a), checkup.key_of(b))
        self.assertNotEqual(checkup.key_of(a), checkup.key_of(f("sonarr", "log error x15", a["detail"])))

    def test_the_same_error_on_another_file_is_not_new(self):
        # the sweep groups lines by their pattern but keeps the first line it saw as the detail
        def sonarr(path):
            return dict(f("sonarr", "log error x40", f"[Error] Import failed, path does not exist: {path}"),
                        pattern="[Error] Import failed, path does not exist: <path>")
        yesterday = sonarr("/downloads/sb-shows/Fauda.S04E01.720p")
        today = sonarr("/downloads/sb-shows/Slow.Horses.S05E02.1080p")
        self.assertEqual(checkup.key_of(yesterday), checkup.key_of(today))
        self.assertEqual(checkup.choose([today], {checkup.key_of(yesterday)})["new"], [])

    def test_a_bad_line_folds_its_echoes_into_one_line(self):
        c = checkup.choose([UPLINK] + NIGHT, set())
        self.assertEqual([x["where"] for x in c["uplink"]], ["uplink"])
        self.assertEqual({x["where"] for x in c["echo"]}, {"gluetun", "bazarr"})       # timeouts and connection errors
        self.assertIn("sonarr", [x["where"] for x in c["new"]])                          # a missing path is not the line
        text = checkup.render(c)
        self.assertIn("🌐 incident 24 Dec", text)
        self.assertIn("are that line, not those apps", text)
        self.assertNotIn("<b>gluetun</b>", text)

    def test_without_a_bad_line_timeouts_are_shown_as_they_are(self):
        c = checkup.choose(NIGHT, set())
        self.assertEqual(c["echo"], [])
        self.assertIn("gluetun", [x["where"] for x in c["new"]])


class Message(unittest.TestCase):
    def test_one_line_per_container_and_no_time_stamps(self):
        text = checkup.render(checkup.choose(NIGHT, set()))
        self.assertIn("<b>gluetun</b>: 2,222 error lines, 2 kinds", text)
        self.assertEqual(text.count("<b>gluetun</b>"), 1)
        self.assertIn("<code>WARN [vpn] restarting VPN", text)                 # the stamp is gone
        self.assertLess(text.index("/storage/shows"), text.index("docker-stats"))
        self.assertLess(text.index("docker-stats"), text.index("gluetun"))     # restarts before log lines
        self.assertLess(len(text), 4096)

    def test_keys_in_a_log_line_are_not_shown(self):
        bad = f("sonarr", "log error x30", "GET http://gluetun:9117/api?t=tvsearch&apikey=abcdefghijklmnop1234&limit=100: 400")
        text = checkup.render(checkup.choose([bad], set()))
        self.assertNotIn("abcdefghijklmnop1234", text)

    def test_problems_that_stay_are_named_again_the_rest_only_counted(self):
        seen = {checkup.key_of(x) for x in NIGHT}
        text = checkup.render(checkup.choose(NIGHT, seen))
        self.assertIn("Still a problem", text)
        self.assertIn("/storage/shows", text)
        self.assertIn("5 things from before still there", text)       # two gluetun kinds, three others
        self.assertNotIn("New since yesterday", text)


class Job(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for p in (mock.patch.dict(os.environ, {"CHECKUP_STATE_FILE": os.path.join(tmp.name, "s.json")}),
                  mock.patch.object(checkup, "OWNER_ID", 42)):
            p.start()
            self.addCleanup(p.stop)
        self.sent = []

    def run_job(self, report, fail=False):
        async def send(chat, text, **kw):
            if fail:
                raise RuntimeError("Timed out")
            self.sent.append((chat, text, kw.get("reply_markup")))
        with mock.patch.object(checkup, "_sweep", return_value=report):
            asyncio.run(checkup.checkup_job(SimpleNamespace(bot=SimpleNamespace(send_message=send))))

    def test_first_day_tells_second_day_is_quiet_third_day_tells_what_is_new(self):
        quiet = [x for x in NIGHT if x["level"] != "PROBLEM"]
        self.run_job({"hours": 24, "findings": quiet})
        self.assertEqual(len(self.sent), 1)
        self.assertIn("docker-stats", self.sent[0][1])
        self.run_job({"hours": 24, "findings": quiet})
        self.assertEqual(len(self.sent), 1)                                    # nothing new: no message
        self.run_job({"hours": 24, "findings": quiet + [f("plex", "restarted 3 times")]})
        self.assertEqual(len(self.sent), 2)
        self.assertIn("plex", self.sent[1][1])
        self.assertNotIn("<b>docker-stats</b>", self.sent[1][1])

    def test_a_message_that_could_not_be_sent_is_new_again_next_time(self):
        self.run_job({"hours": 24, "findings": NIGHT}, fail=True)
        self.assertEqual(checkup.load_seen(), set())
        self.run_job({"hours": 24, "findings": NIGHT})
        self.assertEqual(len(self.sent), 1)
        self.assertIn("New since yesterday", self.sent[0][1])

    def test_a_check_up_that_did_not_run_sends_nothing_and_forgets_nothing(self):
        checkup.save_seen({"a|b"})
        self.run_job({"error": "timed out"})
        self.assertEqual(self.sent, [])
        self.assertEqual(checkup.load_seen(), {"a|b"})

    def test_all_clear_is_quiet(self):
        self.run_job({"hours": 24, "findings": []})
        self.assertEqual(self.sent, [])

    def test_switch(self):
        with mock.patch.dict(os.environ, {"CHECKUP": "off"}):
            self.assertFalse(checkup.enabled())
        with mock.patch.dict(os.environ, {"CHECKUP": ""}):
            self.assertTrue(checkup.enabled())


if __name__ == "__main__":
    unittest.main()
