"""Tests for .github/scripts/live-snapshot.py (the live figures on the demo site).

Run: python3 -m unittest discover -s scripts/tests -v
GitHub is a stand-in (a dict of API paths); nothing leaves the machine.
"""
from __future__ import annotations

import copy
import datetime as dt
import importlib.util
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / ".github" / "scripts" / "live-snapshot.py"
spec = importlib.util.spec_from_file_location("live_snapshot", SCRIPT)
ls = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ls)

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 12, 18, 22, 37, 12, tzinfo=UTC)


def ts(days_ago: float = 0, minutes_ago: float = 0) -> str:
    return (NOW - dt.timedelta(days=days_ago, minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def pr(merged_days_ago, open_minutes, title="Secret project at home-pi.example"):
    merged = ts(merged_days_ago) if merged_days_ago is not None else None
    created = ts(merged_days_ago or 0, open_minutes)
    return {"merged_at": merged, "created_at": created, "updated_at": merged or created, "title": title,
            "user": {"login": "someone"}, "head": {"ref": "feature/private-name"}}


def run(conclusion, minutes, days_ago=1, name="Pi checks"):
    return {"conclusion": conclusion, "name": name, "run_started_at": ts(days_ago, minutes),
            "updated_at": ts(days_ago), "head_branch": "secret-branch", "actor": {"login": "someone"}}


class BuildTests(unittest.TestCase):
    def test_counts_merges_per_day_and_median_lead_time(self):
        prs = [pr(0, 30), pr(0, 10), pr(2, 60), pr(20, 5), pr(None, 99)]
        s = ls.check(ls.build([], prs, None, NOW, 14))
        self.assertEqual(len(s["deploys"]), 14)
        self.assertEqual(s["deploys"][-1], 2)       # today
        self.assertEqual(s["deploys"][-3], 1)       # two days ago
        self.assertEqual(sum(s["deploys"]), 3)      # 20 days ago and unmerged are left out
        self.assertEqual(s["lead_minutes_median"], 30)

    def test_ci_success_rate_and_median_duration(self):
        runs = [run("success", 4), run("success", 6), run("failure", 10), run("cancelled", 50),
                run("skipped", 0), run(None, 3)]
        s = ls.check(ls.build(runs, [], None, NOW, 14))
        self.assertEqual(s["ci"], {"runs": 3, "success_pct": 66.7, "median_minutes": 6.0})

    def test_generated_is_rounded_to_ten_minutes(self):
        self.assertEqual(ls.build([], [], None, NOW, 7)["generated"], "2026-12-18T22:30Z")

    def test_generated_rounds_down_across_the_hour(self):
        for minute, want in ((0, "22:00"), (9, "22:00"), (10, "22:10"), (59, "22:50")):
            at = NOW.replace(minute=minute, second=59)
            self.assertEqual(ls.build([], [], None, at, 7)["generated"], f"2026-12-18T{want}Z")

    def test_a_merge_at_midnight_counts_for_the_new_day(self):
        midnight = NOW.replace(hour=0, minute=0, second=0)
        p = {"merged_at": midnight.strftime("%Y-%m-%dT%H:%M:%SZ"), "created_at": ts(1),
             "updated_at": midnight.strftime("%Y-%m-%dT%H:%M:%SZ")}
        s = ls.check(ls.build([], [p], None, NOW, 3))
        self.assertEqual(s["deploys"], [0, 0, 1])

    def test_empty_inputs_give_nulls_not_errors(self):
        s = ls.check(ls.build([], [], None, NOW, 14))
        self.assertIsNone(s["lead_minutes_median"])
        self.assertIsNone(s["ci"]["success_pct"])
        self.assertNotIn("pi", s)

    def test_nothing_identifying_reaches_the_output(self):
        s = ls.build([run("success", 3)], [pr(0, 10)], {"up_days": 9.2, "temp_c": 54}, NOW, 14)
        text = json.dumps(ls.check(s))
        for leak in ("someone", "secret", "private", "home-pi", "Pi checks", "feature/"):
            self.assertNotIn(leak, text)


class CheckTests(unittest.TestCase):
    def good(self):
        return ls.build([run("success", 3)], [pr(0, 10)],
                        {"up_days": 9.2, "temp_c": 54, "containers_running": 14, "containers_total": 15}, NOW, 14)

    def test_good_snapshot_passes(self):
        ls.check(self.good())

    def test_rejects_extra_keys_and_strings(self):
        cases = []
        s = self.good(); s["host"] = "raspberrypi"; cases.append(s)
        s = self.good(); s["ci"]["runner"] = "pi"; cases.append(s)
        s = self.good(); s["pi"]["ip"] = "192.0.2.1"; cases.append(s)
        s = self.good(); s["ci"]["runs"] = "12"; cases.append(s)
        s = self.good(); s["deploys"][0] = "x"; cases.append(s)
        s = self.good(); s["generated"] = "2026-12-18T22:30Z/x"; cases.append(s)
        s = self.good(); s["deploys"] = s["deploys"][:-1]; cases.append(s)
        s = self.good(); s["pi"]["temp_c"] = 900; cases.append(s)
        s = self.good(); s["pi"]["containers_running"] = 16; cases.append(s)
        s = self.good(); s["ci"]["success_pct"] = True; cases.append(s)
        for bad in cases:
            with self.assertRaises(ValueError, msg=json.dumps(bad)[:120]):
                ls.check(copy.deepcopy(bad))


class FetchTests(unittest.TestCase):
    def test_merged_pages_stop_at_the_window(self):
        since = NOW - dt.timedelta(days=13)
        page1 = [pr(i / 10, 5) for i in range(100)]
        calls = []

        def get(path):
            calls.append(path)
            return page1 if path.endswith("&page=1") else [pr(40, 5)]

        got = ls.fetch_merged(get, "o/r", since)
        self.assertEqual(len(got), 100)
        self.assertEqual(len(calls), 2)

    def test_runs_stop_on_short_page(self):
        calls = []

        def get(path):
            calls.append(path)
            return {"workflow_runs": [run("success", 1)] * 3}

        self.assertEqual(len(ls.fetch_runs(get, "o/r", NOW)), 3)
        self.assertEqual(len(calls), 1)
        self.assertIn("created=%3E%3D2026-12-18", calls[0])


if __name__ == "__main__":
    unittest.main()
