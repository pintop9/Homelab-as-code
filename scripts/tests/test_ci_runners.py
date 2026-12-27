"""The "CI runners" dashboard (role monitoring): its collector, its wiring and the dashboard.

monitoring/ci-runners/exporter.py runs in a container on the Pi and reads GitHub's API; here
its parts are tested against answers shaped like GitHub's, with a fake GitHub (no network).
"""
import importlib.util
import json
import os
import re
import tempfile
import unittest
import urllib.error
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
MON = ROOT / "monitoring"

spec = importlib.util.spec_from_file_location("pi_ci_runners", MON / "ci-runners" / "exporter.py")
ex = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ex)

_h = importlib.util.spec_from_file_location("pi_hardening_ci", Path(__file__).with_name("test_compose_hardening.py"))
hardening = importlib.util.module_from_spec(_h)
_h.loader.exec_module(hardening)
SVC = "\n".join(hardening.services((ROOT / "docker-compose.yml").read_text())["ci-runners"])

NOW = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc).timestamp()
FAKE_TOKEN = "ci-only-dummy"


def iso(minutes_ago: float) -> str:
    return datetime.fromtimestamp(NOW - minutes_ago * 60, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def job(status="completed", conclusion="success", runner="pi-1", wf="Pi checks", name="scripts",
        created=30, started=25, ended=20, labels=("self-hosted", "pi"), group="Default"):
    return {"status": status, "conclusion": conclusion if status == "completed" else None,
            "workflow_name": wf, "name": name, "runner_name": runner, "runner_group_name": group,
            "created_at": iso(created) if created is not None else None,
            "started_at": iso(started) if started is not None else None,
            "completed_at": iso(ended) if ended is not None else None, "labels": list(labels),
            "steps": [{"name": "big"}] * 3}


RUNNERS = [
    {"name": "pi-1", "os": "Linux", "status": "online", "busy": True,
     "labels": [{"name": "self-hosted", "type": "read-only"}, {"name": "pi", "type": "custom"}]},
    {"name": "pcci-1", "os": "Linux", "status": "offline", "busy": False,
     "labels": [{"name": "pad-ci", "type": "custom"}, {"name": "pc-ci", "type": "custom"}]},
]


def samples(text):
    out = {}
    for ln in text.splitlines():
        if ln.startswith("#") or not ln:
            continue
        m = re.fullmatch(r'(\w+)(?:\{(.*)\})? (\S+)', ln)
        assert m, ln
        labels = frozenset(re.findall(r'(\w+)="((?:[^"\\]|\\.)*)"', m.group(2) or ""))
        out[(m.group(1), labels)] = float(m.group(3))
    return out


class SummaryTest(unittest.TestCase):
    def setUp(self):
        jobs = [
            job(),                                                            # waited 5 min, ran 5 min
            job(conclusion="failure", created=60, started=40, ended=30),      # waited 20, ran 10
            job(runner="GitHub Actions 12", group="GitHub Actions", wf="Compose smoke", name="smoke"),
            job(conclusion="skipped", runner="", started=10, ended=10),       # never ran: left out
            job(ended=60 * 30, created=60 * 31, started=60 * 30.5),           # older than the window
            job(status="queued", runner="", started=None, ended=None, created=12, labels=("self-hosted", "pi-gate")),
            job(status="queued", runner="", started=None, ended=None, created=3, labels=("self-hosted", "pi-gate")),
            job(status="in_progress", started=2, ended=None),
        ]
        s = ex.summarize(RUNNERS, jobs, NOW, 24)
        self.text = ex.render(s, {"up": True, "token": True, "runners_ok": True, "rate": 4900,
                                  "codes": {"200": 5, "304": 2}, "took": 0.5, "last_poll": NOW})
        self.s = samples(self.text)

    def v(self, metric, **labels):
        return self.s[(metric, frozenset(labels.items()))]

    def test_runners_online_and_busy(self):
        self.assertEqual(self.v("pi_ci_runner_online", runner="pi-1", os="Linux"), 1)
        self.assertEqual(self.v("pi_ci_runner_online", runner="pcci-1", os="Linux"), 0)
        self.assertEqual(self.v("pi_ci_runner_busy", runner="pi-1", os="Linux"), 1)
        self.assertEqual(self.v("pi_ci_runner_info", runner="pcci-1", os="Linux", labels="pad-ci,pc-ci"), 1)

    def test_queue_now(self):
        self.assertEqual(self.v("pi_ci_jobs_waiting", labels="pi-gate"), 2)
        self.assertEqual(self.v("pi_ci_job_wait_oldest_seconds", labels="pi-gate"), 12 * 60)
        self.assertEqual(self.v("pi_ci_jobs_running", runner="pi-1", workflow="Pi checks"), 1)

    def test_finished_jobs_in_the_window(self):
        self.assertEqual(self.v("pi_ci_window_jobs", runner="pi-1", workflow="Pi checks", conclusion="success"), 1)
        self.assertEqual(self.v("pi_ci_window_jobs", runner="pi-1", workflow="Pi checks", conclusion="failure"), 1)
        self.assertEqual(self.v("pi_ci_window_jobs", runner="github-hosted", workflow="Compose smoke",
                                conclusion="success"), 1)
        self.assertNotIn("skipped", self.text.split("# HELP pi_ci_window_jobs")[1].split("# HELP")[0])

    def test_run_and_wait_times(self):
        self.assertEqual(self.v("pi_ci_window_job_seconds", runner="pi-1", workflow="Pi checks", stat="avg"), 450)
        self.assertEqual(self.v("pi_ci_window_job_seconds", runner="pi-1", workflow="Pi checks", stat="max"), 600)
        self.assertEqual(self.v("pi_ci_window_wait_seconds", runner="pi-1", stat="max"), 1200)
        self.assertEqual(self.v("pi_ci_window_wait_seconds", runner="pi-1", stat="p90"), 1200)

    def test_last_job_per_runner(self):
        # two "scripts" jobs on pi-1: the newer one (ended 20 min ago, passed) is shown
        self.assertEqual(self.v("pi_ci_last_job_timestamp_seconds", runner="pi-1", workflow="Pi checks",
                                job_name="scripts", conclusion="success"), NOW - 20 * 60)

    def test_health_and_help(self):
        self.assertEqual(self.v("pi_ci_up"), 1)
        self.assertEqual(self.v("pi_ci_api_rate_remaining"), 4900)
        self.assertEqual(self.v("pi_ci_api_requests_total", code="304"), 2)
        for name, (typ, _) in ex.METRICS.items():
            self.assertIn(f"# TYPE {name} {typ}", self.text)

    def test_no_job_label_named_job(self):
        # VictoriaMetrics' own "job" label (the scrape job) would replace it
        self.assertNotRegex(self.text, r'[{,]job="')

    def test_hosted_runner_and_labels(self):
        self.assertEqual(ex.runner_of({"runner_name": "GitHub Actions 3", "runner_group_name": "GitHub Actions"}),
                         "github-hosted")
        self.assertEqual(ex.runner_of({"runner_name": None}), "")
        self.assertEqual(ex.asked_labels({"labels": ["self-hosted"]}), "self-hosted")
        self.assertEqual(ex.pct([1, 2, 3, 4, 5, 6, 7, 8, 9, 10], 0.9), 9)
        self.assertEqual(ex.esc('a"b\\c'), 'a\\"b\\\\c')


class TokenTest(unittest.TestCase):
    def read(self, text, env=None):
        with tempfile.NamedTemporaryFile("w", suffix=".env", delete=False) as f:
            f.write(text)
        try:
            clean = {k: v for k, v in os.environ.items() if k not in ("CI_RUNNERS_TOKEN", "CI_RUNNERS_REPO")}
            with mock.patch.object(ex, "TOKEN_FILE", f.name), mock.patch.dict(os.environ, {**clean, **(env or {})},
                                                                                clear=True):
                return ex.settings()
        finally:
            os.unlink(f.name)

    def test_ghr_token_first_then_github_token(self):
        self.assertEqual(self.read("GITHUB_TOKEN=b\nGHR_GITHUB_TOKEN=a\n")[0], "a")
        self.assertEqual(self.read('export GITHUB_TOKEN="b c"\n')[0], "b c")
        self.assertEqual(self.read("GHR_GITHUB_TOKEN=\nGITHUB_TOKEN=b  # the bot's\n")[0], "b")
        self.assertEqual(self.read("TELEGRAM_TOKEN=x\n")[0], "")

    def test_only_those_keys_are_read(self):
        got = ex.parse_env("OTHER_SECRET=x\nGHR_GITHUB_TOKEN=a\n", ("GHR_GITHUB_TOKEN",))
        self.assertEqual(got, {"GHR_GITHUB_TOKEN": "a"})

    def test_repo_and_env_override(self):
        self.assertEqual(self.read("GSBOT_GITHUB_REPO=me/repo\n")[1], "me/repo")
        self.assertEqual(self.read("")[1], "your-github-user/homelab-as-code")
        self.assertEqual(self.read("GHR_GITHUB_TOKEN=a\n", {"CI_RUNNERS_TOKEN": "z"})[0], "z")

    def test_missing_file_means_no_token_and_no_calls(self):
        with mock.patch.object(ex, "TOKEN_FILE", "/nonexistent/gsbot.env"), \
                mock.patch.dict(os.environ, {"CI_RUNNERS_TOKEN": ""}):
            c = ex.Collector(gh_factory=lambda t: self.fail("no token: GitHub must not be asked"))
            c.poll(NOW)
            s = samples(c.text())
        self.assertEqual(s[("pi_ci_token_set", frozenset())], 0)
        self.assertEqual(s[("pi_ci_up", frozenset())], 0)


class FakeGitHub:
    """Answers like GitHub; counts what was asked."""

    def __init__(self, token, runs, jobs_by_run, runners_code=200):
        self.token, self.runs, self.jobs_by_run, self.runners_code = token, runs, jobs_by_run, runners_code
        self.asked: list[str] = []
        self.rate_remaining, self.codes = 4000, {"200": 0}

    def get(self, path):
        self.asked.append(path)
        if "/runners" in path:
            if self.runners_code != 200:
                raise urllib.error.HTTPError(path, self.runners_code, "no", {}, None)
            return {"runners": RUNNERS}
        if re.search(r"/runs\?", path):
            return {"workflow_runs": self.runs}
        rid = int(re.search(r"/runs/(\d+)/jobs", path).group(1))
        return {"jobs": [dict(j) for j in self.jobs_by_run[rid]]}

    def forget(self, keep):
        pass


class CollectorTest(unittest.TestCase):
    def collector(self, fake):
        c = ex.Collector(gh_factory=lambda t: fake)
        return c

    def poll(self, c, token=FAKE_TOKEN):
        with mock.patch.object(ex, "settings", return_value=(token, "o/r")):
            c.poll(NOW)

    def test_finished_runs_read_once_running_ones_every_round(self):
        runs = [{"id": 1, "status": "completed", "updated_at": "u1", "name": "Pi checks"},
                {"id": 2, "status": "in_progress", "updated_at": "u2", "name": "AI review"}]
        fake = FakeGitHub(FAKE_TOKEN, runs, {1: [job()], 2: [job(status="in_progress", ended=None)]})
        c = self.collector(fake)
        self.poll(c)
        self.poll(c)
        job_reads = [p for p in fake.asked if "/jobs" in p]
        self.assertEqual(job_reads.count("/repos/o/r/actions/runs/1/jobs?per_page=100"), 1)
        self.assertEqual(job_reads.count("/repos/o/r/actions/runs/2/jobs?per_page=100"), 2)
        s = samples(c.text())
        self.assertEqual(s[("pi_ci_up", frozenset())], 1)
        self.assertEqual(s[("pi_ci_jobs_running", frozenset({("runner", "pi-1"), ("workflow", "Pi checks")}))], 1)
        # a re-run changes updated_at: read again
        runs[0]["updated_at"] = "u1b"
        self.poll(c)
        self.assertEqual([p for p in fake.asked if "/runs/1/jobs" in p].__len__(), 2)

    def test_only_needed_fields_are_kept(self):
        fake = FakeGitHub(FAKE_TOKEN, [{"id": 1, "status": "completed", "updated_at": "u", "name": "x"}],
                          {1: [job()]})
        c = self.collector(fake)
        self.poll(c)
        self.assertNotIn("steps", c.jobs_of[1][1][0])

    def test_job_reads_per_round_are_capped(self):
        runs = [{"id": i, "status": "completed", "updated_at": "u", "name": "w"} for i in range(1, 8)]
        fake = FakeGitHub(FAKE_TOKEN, runs, {i: [job()] for i in range(1, 8)})
        c = self.collector(fake)
        with mock.patch.object(ex, "MAX_JOB_READS", 3):
            self.poll(c)
            self.assertEqual(len([p for p in fake.asked if "/jobs" in p]), 3)
            self.poll(c)
            self.poll(c)
        self.assertEqual(len([p for p in fake.asked if "/jobs" in p]), 7)    # each finished run once

    def test_token_without_runner_access_still_shows_jobs(self):
        fake = FakeGitHub(FAKE_TOKEN, [{"id": 1, "status": "completed", "updated_at": "u", "name": "w"}],
                          {1: [job()]}, runners_code=403)
        c = self.collector(fake)
        self.poll(c)
        s = samples(c.text())
        self.assertEqual(s[("pi_ci_runners_readable", frozenset())], 0)
        self.assertEqual(s[("pi_ci_up", frozenset())], 1)
        self.assertNotIn(FAKE_TOKEN, c.text())

    def test_github_down_keeps_the_last_numbers(self):
        fake = FakeGitHub(FAKE_TOKEN, [{"id": 1, "status": "completed", "updated_at": "u", "name": "w"}],
                          {1: [job()]})
        c = self.collector(fake)
        self.poll(c)
        fake.get = mock.Mock(side_effect=OSError("down"))
        self.poll(c)
        s = samples(c.text())
        self.assertEqual(s[("pi_ci_up", frozenset())], 0)
        self.assertIn("pi_ci_window_jobs", c.text().split("# TYPE pi_ci_window_jobs gauge")[1])

    def test_stuck_runs_older_than_the_window_still_count(self):
        class Fake(FakeGitHub):
            def get(self, path):
                if "status=queued" in path:
                    self.asked.append(path)
                    return {"workflow_runs": [{"id": 9, "status": "queued", "updated_at": "old", "name": "Pi checks"}]}
                return super().get(path)
        fake = Fake(FAKE_TOKEN, [{"id": 1, "status": "completed", "updated_at": "u", "name": "w"}],
                    {1: [job()], 9: [job(status="queued", runner="", started=None, ended=None, created=60 * 48)]})
        c = self.collector(fake)
        self.poll(c)
        s = samples(c.text())
        self.assertEqual(s[("pi_ci_jobs_waiting", frozenset({("labels", "pi")}))], 1)
        self.assertEqual(s[("pi_ci_job_wait_oldest_seconds", frozenset({("labels", "pi")}))], 48 * 3600)
        self.assertTrue(any("status=in_progress" in p for p in fake.asked))

    def test_window_start_is_a_whole_hour(self):
        c = ex.Collector()
        self.assertTrue(c.window_start(NOW + 1234).endswith(":00:00Z"))


class DashboardTest(unittest.TestCase):
    def setUp(self):
        self.dash = json.loads((MON / "grafana/dashboards/ci-runners.json").read_text())
        self.exprs = [t["expr"] for p in self.dash["panels"] for t in p.get("targets", [])]

    def test_every_metric_it_uses_is_made_by_the_collector(self):
        used = {m for e in self.exprs for m in re.findall(r"\bpi_ci_\w+", e)}
        self.assertGreater(len(used), 10)
        self.assertEqual(sorted(used - set(ex.METRICS)), [])

    def test_data_source_ids_and_layout(self):
        ds = (MON / "grafana/provisioning/datasources/victoriametrics.yml").read_text()
        uid = re.search(r"^\s+uid:\s*(\S+)", ds, re.M).group(1)
        ids = [p["id"] for p in self.dash["panels"]]
        self.assertEqual(len(ids), len(set(ids)))
        for p in self.dash["panels"]:
            self.assertLessEqual(p["gridPos"]["x"] + p["gridPos"]["w"], 24, p["title"])
            if p["type"] != "row":
                self.assertEqual(p["datasource"]["uid"], uid, p["title"])

    def expr_of(self, title):
        return next(p for p in self.dash["panels"] if p["title"] == title)["targets"][0]["expr"]

    def test_access_tile_tells_each_problem_apart(self):
        expr = self.expr_of("GitHub access")
        tile = next(p for p in self.dash["panels"] if p["title"] == "GitHub access")
        texts = {k: v["text"] for k, v in tile["fieldConfig"]["defaults"]["mappings"][0]["options"].items()}
        for token, up, runners, want in ((0, 0, 0, "No token"), (1, 0, 1, "GitHub not answering"),
                                         (1, 0, 0, "GitHub not answering"), (1, 1, 0, "No runner list"),
                                         (1, 1, 1, "OK")):
            v = eval(expr.replace("pi_ci_token_set", str(token)).replace("pi_ci_up", str(up))
                     .replace("pi_ci_runners_readable", str(runners)))
            self.assertEqual(texts[str(v)], want, (token, up, runners))

    def test_pass_rate_shows_runners_with_no_passed_job(self):
        self.assertIn("or 0 * sum by (runner) (pi_ci_window_jobs)", self.expr_of("Jobs that passed, per runner"))

    def test_own_uid_not_the_pi_dashboards(self):
        others = {json.loads(f.read_text())["uid"] for f in (MON / "grafana/dashboards").glob("*.json")
                  if f.name != "ci-runners.json"}
        self.assertNotIn(self.dash["uid"], others)


class WiringTest(unittest.TestCase):
    def test_scraped_where_compose_publishes_it(self):
        self.assertIn('"127.0.0.1:9102"', (MON / "victoriametrics/scrape.yml").read_text())
        self.assertIn("- 127.0.0.1:9102:9102", SVC)

    def test_reads_the_bots_settings_read_only_from_a_folder_that_always_exists(self):
        # a file bind of a missing .env would make Docker create a folder there, or fail the whole `up`
        self.assertIn("- ./scripts/gsbot:/run/gsbot:ro", SVC)
        self.assertTrue((ROOT / "scripts" / "gsbot").is_dir())
        self.assertNotIn("gsbot/.env:", SVC)
        self.assertIn("TOKEN_FILE=/run/gsbot/.env", SVC)
        self.assertIn("read_only: true", SVC)
        self.assertIn('profiles: ["monitoring"]', SVC)

    def test_ci_gives_it_no_settings(self):
        ci = (ROOT / "scripts/ci/compose.ci.yml").read_text().split("ci-runners:")[1]
        self.assertIn("volumes: !override", ci)
        self.assertNotIn("gsbot", ci)

    def test_left_out_of_the_chart(self):
        self.assertIn('"ci-runners"', (ROOT / "helm/pi-stack/ci/check-compose-sync.py").read_text())


if __name__ == "__main__":
    unittest.main()
