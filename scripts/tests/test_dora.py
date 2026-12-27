"""scripts/dora.py: DORA numbers from the Pi's deploy history (pi-deploy.sh records, Grafana shows)."""
import importlib.util
import json
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("pi_dora", ROOT / "scripts" / "dora.py")
dora = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dora)

DAY = 86400
NOW = 1_800_000_000


def ev(days_ago, result, commit_ages_h=(), new="n"):
    ts = NOW - days_ago * DAY
    return {"ts": ts, "old": "o", "new": new, "result": result,
            "commit_times": [ts - h * 3600 for h in commit_ages_h]}


def samples(text):
    out = {}
    for ln in text.splitlines():
        if ln and not ln.startswith("#"):
            m = re.fullmatch(r'(\w+)(\{.*\})? (\S+)', ln)
            assert m, ln
            out[m.group(1) + (m.group(2) or "")] = float(m.group(3))
    return out


class ComputeTest(unittest.TestCase):
    def test_windows_frequency_failure_rate_and_restore(self):
        events = [ev(40, "ok", (1,)),                 # outside both windows
                  ev(20, "ok", (2, 4)),
                  ev(6, "rolled_back", (1,)),
                  ev(5.5, "ok", (30,)),                # fixed half a day later
                  ev(1, "ok", (1, 2, 3))]
        m = dora.compute(events, NOW)
        self.assertEqual(m["totals"], {"ok": 4, "rolled_back": 1, "unhealthy": 0})
        self.assertEqual(m["7d"]["deploys"], 2)
        self.assertEqual(m["30d"]["deploys"], 3)
        self.assertAlmostEqual(m["7d"]["failure_ratio"], 1 / 3)
        self.assertAlmostEqual(m["30d"]["failure_ratio"], 1 / 4)
        self.assertEqual(m["7d"]["restore_p50"], 0.5 * DAY)
        # lead times in 30d (ok deploys only): 2,4,30,1,2,3 h → median 2.5 h
        self.assertEqual(m["30d"]["lead_p50"], 2.5 * 3600)
        self.assertEqual(m["last"]["rolled_back"], NOW - 6 * DAY)

    def test_empty_history(self):
        m = dora.compute([], NOW)
        self.assertEqual(m["7d"]["deploys"], 0)
        self.assertIsNone(m["7d"]["failure_ratio"])
        self.assertIsNone(m["30d"]["lead_p50"])
        s = samples(dora.render(m, NOW))
        self.assertEqual(s['pi_dora_deploys{window="7d"}'], 0)
        self.assertNotIn('pi_dora_change_failure_ratio{window="7d"}', s)   # no deploys: no rate, not 0%
        self.assertEqual(s["pi_dora_generated_timestamp_seconds"], NOW)

    def test_unhealthy_deploy_left_running_is_a_failure_not_a_deploy(self):
        # health check failed but nothing rolled it back (report mode, no snapshot)
        events = [ev(3, "ok", (1,)), ev(2, "unhealthy", (5,)), ev(1, "ok", (1,))]
        m = dora.compute(events, NOW)["7d"]
        self.assertEqual(m["deploys"], 2)                    # not counted as a deploy that went through
        self.assertAlmostEqual(m["failure_ratio"], 1 / 3)
        self.assertEqual(m["restore_p50"], DAY)              # until the next good deploy
        self.assertEqual(m["lead_p50"], 3600)                # its 5 h commit isn't a lead time

    def test_unfixed_failure_has_no_restore_time(self):
        self.assertIsNone(dora.compute([ev(1, "ok"), ev(0.5, "rolled_back")], NOW)["7d"]["restore_p50"])

    def test_quantile(self):
        self.assertEqual(dora.quantile([5], 0.9), 5)
        self.assertEqual(dora.quantile([1, 2, 3, 4], 0.5), 2.5)
        self.assertAlmostEqual(dora.quantile(list(range(1, 11)), 0.9), 9.1)

    def test_commits_from_the_future_count_as_zero(self):
        e = ev(1, "ok")
        e["commit_times"] = [e["ts"] + 60]           # clock skew between laptop and Pi
        self.assertEqual(dora.compute([e], NOW)["7d"]["lead_p50"], 0)


class RenderTest(unittest.TestCase):
    def test_timestamps_keep_every_digit(self):
        now = 1_797_712_345                           # not round: `:g` would write 1.79771e+09
        e = {"ts": now - 3600, "old": "o", "new": "n", "result": "ok", "commit_times": [now - 7201]}
        text = dora.render(dora.compute([e], now), now)
        self.assertIn(f"pi_dora_generated_timestamp_seconds {now}\n", text)
        self.assertIn(f'pi_deploy_last_timestamp_seconds{{result="ok"}} {now - 3600}\n', text)
        self.assertNotIn("e+", text)
        self.assertEqual(dora.fmt_num(0.3333), "0.3333")
        self.assertEqual(dora.fmt_num(2.0), "2")

    def test_metrics_and_names_the_dashboard_uses(self):
        text = dora.render(dora.compute([ev(2, "ok", (1, 3)), ev(1, "rolled_back")], NOW), NOW)
        s = samples(text)
        self.assertEqual(s['pi_deploys_total{result="ok"}'], 1)
        self.assertEqual(s['pi_deploys_total{result="rolled_back"}'], 1)
        self.assertEqual(s['pi_dora_lead_time_seconds{window="7d",quantile="0.5"}'], 2 * 3600)
        self.assertEqual(s['pi_dora_change_failure_ratio{window="30d"}'], 0.5)
        for name in re.findall(r"^# TYPE (\w+)", text, re.M):
            self.assertTrue(name.startswith(("pi_dora_", "pi_deploy")), name)


class FilesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(subprocess.run, ["rm", "-rf", str(self.tmp)])
        self.env = mock.patch.dict(os.environ, {"DORA_DIR": str(self.tmp / "d")})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        g = lambda *a: subprocess.run(["git", "-C", str(self.repo), *a], check=True, capture_output=True,
                                       env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                                            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})
        g("init", "-q")
        g("commit", "-q", "--allow-empty", "-m", "a")
        self.old = self.rev()
        g("commit", "-q", "--allow-empty", "-m", "b", "--date", "2026-01-01T00:00:00Z")
        g("commit", "-q", "--allow-empty", "-m", "c")
        self.new = self.rev()

    def rev(self):
        return subprocess.run(["git", "-C", str(self.repo), "rev-parse", "HEAD"],
                              capture_output=True, text=True, check=True).stdout.strip()

    def record(self, result):
        return dora.main(["record", "--result", result, "--old", self.old, "--new", self.new,
                          "--repo", str(self.repo)])

    def test_record_writes_history_and_metrics(self):
        self.assertEqual(self.record("ok"), 0)
        d = self.tmp / "d"
        (e,) = [json.loads(ln) for ln in (d / "history.jsonl").read_text().splitlines()]
        self.assertEqual((e["result"], e["old"], e["new"]), ("ok", self.old, self.new))
        self.assertEqual(len(e["commit_times"]), 2)                 # b and c, not a
        self.assertIn(1767225600, e["commit_times"])                # b's author date
        prom = (d / "dora.prom").read_text()
        self.assertIn('pi_deploys_total{result="ok"} 1', prom)
        self.assertEqual((d / "dora.prom").stat().st_mode & 0o777, 0o644)
        self.assertEqual(d.stat().st_mode & 0o777, 0o755)
        self.assertEqual([p.name for p in d.iterdir() if p.name.endswith(".tmp")], [])

    def test_the_same_failure_retried_counts_once(self):
        for _ in range(3):
            self.record("rolled_back")
        lines = (self.tmp / "d" / "history.jsonl").read_text().splitlines()
        self.assertEqual(len(lines), 1)
        self.record("ok")
        self.assertEqual(len((self.tmp / "d" / "history.jsonl").read_text().splitlines()), 2)

    def test_bad_git_range_still_records(self):
        self.assertEqual(dora.main(["record", "--result", "ok", "--old", "nope", "--new", "nada",
                                    "--repo", str(self.repo)]), 0)
        (e,) = dora.load(self.tmp / "d" / "history.jsonl")
        self.assertEqual(e["commit_times"], [])

    def test_broken_lines_are_skipped(self):
        d = self.tmp / "d"
        d.mkdir()
        (d / "history.jsonl").write_text('not json\n{"ts": 1, "result": "weird"}\n'
                                         + json.dumps(ev(1, "ok")) + "\n")
        self.assertEqual(len(dora.load(d / "history.jsonl")), 1)
        self.assertEqual(dora.main(["metrics"]), 0)
        self.assertTrue((d / "dora.prom").exists())


if __name__ == "__main__":
    unittest.main()
