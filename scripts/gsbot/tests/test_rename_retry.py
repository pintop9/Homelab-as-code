"""Auto-rename survives a qBittorrent timeout: the torrent is tried again, never renamed twice (renamer.py)."""
import asyncio
import os
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest import mock
from unittest.mock import AsyncMock

import renamer


def T(h, name="Show.S01.1080p", save_path="/shows_downloads", **kw):
    return {"hash": h * 40, "name": name, "category": "", "save_path": save_path, "progress": 1,
            "state": "uploading", "size": 1, **kw}


PLAN = {"hash": "a" * 40, "name": "Show", "pairs": [("a.mkv", "b.mkv")]}


class Base(unittest.TestCase):
    def setUp(self):
        d = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.multiple(
            renamer, SETTINGS_FILE=os.path.join(d, "s.json"), LOG_FILE=os.path.join(d, "l.json"), OWNER_ID=42,
            _hermes=None, _alert_log=None))
        self.enterContext(mock.patch.multiple(renamer.torrent, QBIT_SHOWS_PATH="/shows_downloads",
                                              QBIT_MOVIES_PATH="/movies_downloads"))
        self.enterContext(mock.patch.object(renamer.torrent, "qbit_is_configured", return_value=True))
        self.enterContext(mock.patch.object(renamer.torrent, "pi_qbit_parked", return_value=False))
        renamer.save_settings(dict(renamer.DEFAULTS, baseline=1, done=[], junk=False))
        self.bot = SimpleNamespace(send_message=AsyncMock())
        self.now = 1_000_000.0

    def round(self, items, **patches):
        with mock.patch.object(renamer.torrent, "qbit_downloads", return_value=items), \
                mock.patch.object(renamer.time, "time", side_effect=lambda: self.now), \
                mock.patch.multiple(renamer, INTERVAL=120, **patches):
            asyncio.run(renamer.auto_job(SimpleNamespace(bot=self.bot, application=None)))
        return renamer.load_settings()

    def texts(self):
        return [c.args[1] for c in self.bot.send_message.await_args_list]


class Retry(Base):
    def test_a_timeout_is_tried_again_later_and_then_renamed(self):
        plan = mock.Mock(side_effect=[TimeoutError("qBit"), PLAN])
        apply = mock.Mock(return_value=([("a.mkv", "b.mkv")], []))
        s = self.round([T("a")], make_plan=plan, apply_plan=apply)
        self.assertEqual(s["done"], [])
        self.now += 60
        self.round([T("a")], make_plan=plan, apply_plan=apply)
        self.assertEqual(plan.call_count, 1)                     # backs off: not every round
        self.now += 3600
        s = self.round([T("a")], make_plan=plan, apply_plan=apply)
        self.assertEqual((s["done"], s.get("retry")), (["a" * 40], {}))
        self.assertEqual(len(self.texts()), 1)

    def test_after_five_tries_it_is_left_and_the_owner_is_told_once(self):
        plan = mock.Mock(side_effect=TimeoutError("qBit"))
        for _ in range(9):
            s = self.round([T("a")], make_plan=plan)
            self.now += 86400
        self.assertEqual(plan.call_count, 5)
        self.assertEqual(s["done"], ["a" * 40])
        self.assertEqual(len(self.texts()), 1)
        self.assertIn("5 tries", self.texts()[0])

    def test_a_file_that_timed_out_inside_the_plan_is_tried_again(self):
        plan = mock.Mock(return_value=PLAN)
        apply = mock.Mock(side_effect=[([], [("a.mkv", "timed out")]), ([("a.mkv", "b.mkv")], [])])
        self.assertEqual(self.round([T("a")], make_plan=plan, apply_plan=apply)["done"], [])
        self.now += 3600
        self.assertEqual(self.round([T("a")], make_plan=plan, apply_plan=apply)["done"], ["a" * 40])

    def test_a_taken_name_is_final(self):
        s = self.round([T("a")], make_plan=mock.Mock(return_value=PLAN), apply_plan=mock.Mock(
            return_value=([], [("a.mkv", "a file with that name already exists")])))
        self.assertEqual(s["done"], ["a" * 40])

    def test_one_bad_torrent_does_not_block_the_ones_after_it(self):
        def owned(t):
            if t["hash"][0] == "a":
                raise ValueError("odd category")
            return False
        plan = mock.Mock(return_value={"pairs": []})
        s = self.round([T("a"), T("b", progress="?"), T("c")], arr_owned=owned, make_plan=plan)
        self.assertEqual(s["done"], ["c" * 40])

    def test_done_is_saved_before_the_message(self):
        seen = []
        self.bot.send_message.side_effect = lambda *a, **k: seen.append(renamer.load_settings()["done"])
        self.round([T("a")], make_plan=mock.Mock(return_value=PLAN),
                   apply_plan=mock.Mock(return_value=([("a.mkv", "b.mkv")], [])))
        self.assertEqual(seen, [["a" * 40]])

    def test_undo_while_a_retry_waits_ends_the_retries(self):
        h = "a" * 40
        s = renamer.load_settings()
        s["retry"] = {h: {"n": 1, "at": 0}}
        renamer.save_settings(s)
        renamer._save_log({h: {"name": "Show", "pairs": [("a.mkv", "b.mkv")]}})
        qb = SimpleNamespace(files=lambda _h: [{"name": "b.mkv"}], _call=lambda *a: None)
        with mock.patch.object(renamer.torrent, "_get_qbit", return_value=qb):
            renamer.undo(h)
        s = renamer.load_settings()
        self.assertEqual((s["done"], s["retry"]), ([h], {}))

    def during_b(self, act):
        """A failed once and waits; `act` runs while the job renames B. Returns the settings after the job."""
        h = "a" * 40
        s = renamer.load_settings()
        s["retry"] = {h: {"n": 1, "at": self.now + 60}}
        renamer.save_settings(s)
        renamer._save_log({h: {"name": "Show", "pairs": [("a.mkv", "b.mkv")]}})
        qb = SimpleNamespace(files=lambda _h: [{"name": "b.mkv"}], _call=lambda *a: None)

        def plan(_t, _s, **_k):
            t = threading.Thread(target=act)
            t.start()
            t.join(0.5)              # an undo may have to wait for the rename that runs now
            self.addCleanup(t.join)
            self.acting = t
            return PLAN
        with mock.patch.object(renamer.torrent, "_get_qbit", return_value=qb):
            self.round([T("a"), T("b")], make_plan=mock.Mock(side_effect=plan),
                       apply_plan=mock.Mock(return_value=([("a.mkv", "b.mkv")], [])))
            self.acting.join(10)
        return renamer.load_settings()

    def test_undo_while_another_torrent_is_renamed_is_kept(self):
        s = self.during_b(lambda: renamer.undo("a" * 40))
        self.assertEqual((sorted(s["done"]), s["retry"]), (["a" * 40, "b" * 40], {}))
        self.now += 86400
        plan = mock.Mock(return_value=PLAN)
        self.round([T("a"), T("b")], make_plan=plan)
        plan.assert_not_called()

    def test_a_setting_changed_while_the_job_runs_is_kept(self):
        def off():
            s = renamer.load_settings()
            s["auto"] = False
            renamer.save_settings(s)
        s = self.during_b(off)
        self.assertFalse(s["auto"])
        self.assertIn("b" * 40, s["done"])


class FakeQbit:
    """Renames like qBittorrent; `fail` = old names whose first rename times out."""

    def __init__(self, names, fail=()):
        self.names, self.fail, self.renames = list(names), set(fail), []

    def files(self, _h):
        return [{"name": n, "size": 10 ** 9} for n in self.names]

    def _call(self, _path, d):
        if d["oldPath"] in self.fail:
            self.fail.discard(d["oldPath"])
            raise TimeoutError("timed out")
        self.names[self.names.index(d["oldPath"])] = d["newPath"]
        self.renames.append((d["oldPath"], d["newPath"]))


SHOW = {"id": 1, "name": "Ted Lasso", "premiered": "2020-08-14"}
TITLES = {(1, 1): "Pilot", (1, 2): "Biscuits"}


class PlanTwice(Base):
    def setUp(self):
        super().setUp()
        self.titles = mock.Mock(return_value=TITLES)
        for p in (mock.patch.object(renamer, "lookup_show", return_value=(SHOW, [SHOW])),
                  mock.patch.object(renamer, "episode_titles", self.titles),
                  mock.patch.object(renamer, "library_folders", return_value=[]),
                  mock.patch.object(renamer, "tmdb_movie", return_value=("(500) Days of Summer", 2009))):
            self.enterContext(p)

    def qbit(self, qb):
        self.enterContext(mock.patch.object(renamer.torrent, "_get_qbit", return_value=qb))
        return qb

    def test_already_renamed_names_give_no_pairs(self):
        self.qbit(FakeQbit(["ted.lasso.s01e01.mkv", "ted.lasso.s01e01.en.srt", "ted.lasso.s01e01.HI.en.srt",
                            "ted.lasso.s01e02.mkv"]))
        s = renamer.load_settings()
        first = renamer.make_plan(T("a"), s)
        self.assertEqual(len(first["pairs"]), 4)
        renamer.apply_plan(first, manual=False)
        self.assertEqual(renamer.make_plan(T("a"), s)["pairs"], [])

    def test_already_renamed_movie_gives_no_pairs(self):
        self.qbit(FakeQbit(["500.days.2009.mkv", "500.days.2009.en.srt", "500.days.2009.x.en.srt"]))
        first = renamer.make_movie_plan(T("a"))
        self.assertEqual(len(first["pairs"]), 3)
        renamer.apply_plan(first, manual=False)
        self.assertEqual(renamer.make_movie_plan(T("a"))["pairs"], [])

    def test_a_partly_renamed_show_only_gets_the_rest_even_with_tvmaze_down(self):
        qb = self.qbit(FakeQbit(["ted.lasso.s01e01.mkv", "ted.lasso.s01e01.en.srt", "ted.lasso.s01e02.mkv"],
                                fail=["ted.lasso.s01e01.en.srt", "ted.lasso.s01e02.mkv"]))
        self.round([T("a")])
        self.assertEqual(len(qb.renames), 1)
        self.titles.side_effect = OSError("TVmaze down")
        self.now += 3600
        s = self.round([T("a")])
        base = "Ted Lasso/Season 01/Ted Lasso - S01E01 - Pilot"
        self.assertEqual(sorted(qb.names), sorted([base + ".mkv", base + ".en.srt",
                                                   "Ted Lasso/Season 01/Ted Lasso - S01E02.mkv"]))
        self.assertEqual(len(qb.renames), 3)                     # each file once
        self.assertEqual(s["done"], ["a" * 40])

    def test_a_partly_renamed_movie_keeps_its_name_with_tmdb_down(self):
        qb = self.qbit(FakeQbit(["500.days.2009.mkv", "500.days.2009.en.srt"], fail=["500.days.2009.en.srt"]))
        t = T("a", name="500.days.2009", save_path="/movies_downloads")
        self.round([t])
        with mock.patch.object(renamer, "tmdb_movie", return_value=None):
            self.now += 3600
            self.round([t])
        base = "(500) Days of Summer (2009)/(500) Days of Summer (2009)"
        self.assertEqual(qb.names, [base + ".mkv", base + ".en.srt"])
        self.assertEqual(len(qb.renames), 2)


if __name__ == "__main__":
    unittest.main()
