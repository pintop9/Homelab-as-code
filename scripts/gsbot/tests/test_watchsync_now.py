"""/watchsync: one Plex ⇄ Jellyfin watch-progress pass on demand, never cutting off a running one."""
import asyncio
import unittest
from html.parser import HTMLParser
from unittest import mock

import watchsync_now as ws


def L(level, msg, where="src.main:main:93"):
    """A log line the way jellyplex-watched writes it (loguru format in src/functions.py)."""
    return f"2026-12-17 10:00:00.123 | {level:<8} | {where} - {msg}"


START = [L("INFO", "Dryrun: False", "src.main:main_loop:16"),
         L("INFO", "User Mapping: ", "src.main:main_loop:21"), "  {}"]
LOOP = L("INFO", "Looping in 1800")
RETRY = L("INFO", "Retrying in 1800", "src.main:main:108")
DUNE = L("SUCCESS", "Plex: Dune as watched for owner in Movies", "src.plex:update_watched:528")
HORSES = L("SUCCESS", "Jellyfin: Slow Horses S04E03 as partially watched for 31 minutes for owner in Shows",
           "src.jellyfin_emby:update_watched:740")
ERR = L("ERROR", "Plex: Failed to get token for bob, skipping", "src.plex:update_watched:888")


class _Tags(HTMLParser):
    def __init__(self):
        super().__init__()
        self.stack = []

    def handle_starttag(self, tag, attrs):
        self.stack.append(tag)

    def handle_endtag(self, tag):
        assert self.stack and self.stack[-1] == tag, (self.stack, tag)
        self.stack.pop()


class LogTests(unittest.TestCase):
    def test_reads_the_apps_own_lines(self):
        self.assertEqual(ws.parse_line(DUNE), ("SUCCESS", "Plex: Dune as watched for owner in Movies"))
        self.assertEqual(ws.parse_line("  {"), ("", "{"))
        self.assertEqual(ws.end_of(LOOP), ("done", 1800.0))
        self.assertEqual(ws.end_of(RETRY), ("failed", 1800.0))

    def test_a_title_that_looks_like_the_end_is_not_the_end(self):
        self.assertIsNone(ws.end_of(L("SUCCESS", "Plex: Looping in 5 as watched for owner in Movies")))
        self.assertIsNone(ws.end_of("Looping in 1800"))

    def test_busy_only_while_a_pass_runs(self):
        self.assertFalse(ws.busy(START + [DUNE, LOOP, ""]))
        self.assertTrue(ws.busy([DUNE, LOOP] + START))           # the next pass has started
        self.assertTrue(ws.busy(START))                          # first pass after a start
        self.assertTrue(ws.busy([]))
        self.assertFalse(ws.busy([ERR, RETRY]))                  # a failed pass is over too

    def test_last_pass_is_between_the_last_two_end_lines(self):
        lines = START + [DUNE, LOOP] + START + [HORSES, LOOP]
        self.assertEqual(ws.summarize(ws.last_pass(lines))["changes"],
                         ["Jellyfin: Slow Horses S04E03 as partially watched for 31 minutes for owner in Shows"])
        self.assertEqual(ws.last_pass(START + [DUNE]), START + [DUNE])

    def test_summary(self):
        s = ws.summarize(START + [DUNE, HORSES, ERR, LOOP])
        self.assertEqual((s["state"], len(s["changes"]), len(s["errors"]), s["next"]), ("done", 2, 1, 1800.0))
        self.assertEqual(ws.summarize(START + [ERR, RETRY])["state"], "failed")
        self.assertEqual(ws.summarize(START)["state"], "running")


class TextTests(unittest.TestCase):
    def _ok(self, text):
        self.assertLess(len(text), 4096)
        self.assertNotRegex(text, r"&(?!(amp|lt|gt|quot|#x27);)")
        p = _Tags()
        p.feed(text)
        self.assertEqual(p.stack, [])

    def test_changes_are_listed(self):
        t = ws.result_text(ws.summarize(START + [DUNE, HORSES, LOOP]), 83)
        self._ok(t)
        self.assertIn("Watch sync done", t)
        self.assertIn("1m 23s", t)
        self.assertIn("2 changes", t)
        self.assertIn("Dune as watched", t)
        self.assertIn("Next automatic pass in 30 min", t)

    def test_nothing_to_change(self):
        t = ws.result_text(ws.summarize(START + [LOOP]), 12)
        self._ok(t)
        self.assertIn("already matched", t)

    def test_many_changes_are_counted_not_all_listed(self):
        many = [L("SUCCESS", f"Plex: Film <{i}> & co as watched for owner in Movies") for i in range(30)]
        t = ws.result_text(ws.summarize(many + [LOOP]), 300, waited_for_running=True)
        self._ok(t)
        self.assertIn("30 changes", t)
        self.assertIn("22 more", t)
        self.assertIn("already running", t)

    def test_failed_and_still_running(self):
        t = ws.result_text(ws.summarize([ERR, RETRY]), 5)
        self._ok(t)
        self.assertIn("failed", t)
        self.assertIn("Failed to get token", t)
        self._ok(ws.result_text({"state": "running"}, 900))


class FakeBot:
    def __init__(self):
        self.edits = []

    async def edit_message_text(self, text, chat_id, message_id, parse_mode=None, reply_markup=None):
        self.edits.append(text)

    async def send_message(self, chat_id, text, **kw):
        self.edits.append(text)


class RunTests(unittest.TestCase):
    """The flow with Docker faked: what it restarts, what it waits for, what it says."""

    def _run(self, state, log_calls, force=False):
        calls = iter(log_calls)
        bot = FakeBot()
        restart = mock.Mock(return_value=(True, ""))
        with mock.patch.object(ws, "container_state", return_value=state), \
             mock.patch.object(ws, "logs", side_effect=lambda since=None, tail=None: next(calls, [])), \
             mock.patch.object(ws, "restart", restart), \
             mock.patch.object(ws, "POLL", 0.001), mock.patch.object(ws, "WAIT", 1):
            asyncio.run(ws.run_sync(bot, 1, 2, force))
        self.assertFalse(ws._running)
        return bot.edits, restart.call_count

    def test_idle_restarts_once_and_reports_the_pass(self):
        edits, restarts = self._run("running", [
            START + [LOOP],                    # idle: last pass ended
            START,                             # first look: pass under way
            [DUNE, LOOP],                      # second look: it ended
            START + [DUNE, LOOP],              # the pass's lines since the restart
        ])
        self.assertEqual(restarts, 1)
        self.assertIn("Syncing watch progress", edits[0])
        self.assertIn("1 change between Plex and Jellyfin", edits[-1])

    def test_a_running_pass_is_waited_for_not_restarted(self):
        edits, restarts = self._run("running", [
            START,                             # busy
            [HORSES, LOOP],                    # it ended
            [DUNE, LOOP] + START + [HORSES, LOOP],   # tail: only the last pass counts
        ])
        self.assertEqual(restarts, 0)
        self.assertIn("already running", edits[0])
        self.assertIn("Slow Horses", edits[-1])
        self.assertNotIn("Dune", edits[-1])

    def test_start_over_restarts_even_mid_pass(self):
        _edits, restarts = self._run("running", [[DUNE, LOOP], START + [DUNE, LOOP]], force=True)
        self.assertEqual(restarts, 1)

    def test_never_ending_pass_offers_start_over(self):
        edits, restarts = self._run("running", [START] + [[DUNE]] * 5000)
        self.assertEqual(restarts, 0)
        self.assertIn("still running", edits[-1])

    def test_not_set_up_stopped_or_paused_changes_nothing(self):
        for state, words in (("missing", "isn't set up"), ("stopped", "is off"),
                             ("paused", "paused"), ("unknown", "Docker didn't answer")):
            edits, restarts = self._run(state, [])
            self.assertEqual(restarts, 0, state)
            self.assertIn(words, edits[-1])


class SetupTests(unittest.TestCase):
    def test_runs_where_plex_and_jellyfin_run(self):
        import media_host
        self.assertIn("watchsync", media_host.DEFAULT_MEDIA_CONTAINERS)

    def test_has_a_menu_button(self):
        import menu
        self.assertEqual(menu.ITEMS["wsy"][2], "watchsync")
        self.assertEqual(menu.SECTION_OF["wsy"], "tv")


if __name__ == "__main__":
    unittest.main()
