"""pi_scripts/container_check.py: the verdict on whether a restart would help.
analyze() is pure, so each case is a hand-made `docker inspect` object. Run from hermes/ssh-mcp:
python -m unittest discover -s tests"""
import importlib.util
import os
import unittest

_P = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "pi_scripts", "container_check.py")
_spec = importlib.util.spec_from_file_location("container_check", _P)
cc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cc)

NOW = 1_800_000_000  # 2027-01-15T08:00:00Z


def iso(seconds_ago):
    import time
    return time.strftime("%Y-%m-%dT%H:%M:%S.000000000Z", time.gmtime(NOW - seconds_ago))


def box(running=True, restarting=False, exit_code=0, oom=False, restarts=0, up=7200, health=None,
        nano=0, health_out=""):
    st = {"Running": running, "Restarting": restarting, "ExitCode": exit_code, "OOMKilled": oom,
          "Status": "running" if running else "exited", "StartedAt": iso(up), "FinishedAt": iso(60)}
    if health:
        st["Health"] = {"Status": health, "FailingStreak": 4, "Log": [{"ExitCode": 1, "Output": health_out}]}
    return {"Name": "/sonarr", "State": st, "RestartCount": restarts,
            "HostConfig": {"NanoCpus": nano, "CpuQuota": 0, "CpuPeriod": 0, "Memory": 0,
                           "RestartPolicy": {"Name": "unless-stopped"}}}


def run(c, **kw):
    findings, cause, restart, verdict, nxt = cc.analyze(c, NOW, **kw)
    return " | ".join(findings), cause, restart, verdict, nxt


class RestartVerdict(unittest.TestCase):
    def test_healthy(self):
        _, cause, restart, verdict, _ = run(box(), cpu=[2, 3, 2], log_lines=["GET /api 200"])
        self.assertEqual(restart, "not needed")
        self.assertTrue(verdict.startswith("OK"))

    def test_crash_loop_with_dependency_error(self):
        f, cause, restart, verdict, _ = run(box(restarting=True, restarts=9, up=5),
                                            log_lines=["[Error] Connection refused (db:5432)"] * 9)
        self.assertIn("won't help", restart)
        self.assertIn("dependency", cause)
        self.assertIn("crash-looping", verdict)

    def test_oom_is_only_a_stopgap(self):
        _, cause, restart, verdict, nxt = run(box(running=False, exit_code=137, oom=True))
        self.assertTrue(restart.startswith("stopgap only"))
        self.assertIn('ssh_diagnose(check="oom")', nxt)

    def test_config_error_restart_wont_help(self):
        _, cause, restart, _, _ = run(box(running=False, exit_code=2),
                                      log_lines=["FATAL: missing env DATABASE_URL"])
        self.assertIn("config", cause)
        self.assertIn("won't help", restart)

    def test_clean_exit_needs_no_restart(self):
        _, cause, restart, verdict, _ = run(box(running=False, exit_code=0))
        self.assertIn("not needed", restart)
        self.assertTrue(verdict.startswith("OK"))

    def test_bad_entrypoint(self):
        _, _, restart, verdict, _ = run(box(running=False, exit_code=127))
        self.assertIn("won't help", restart)
        self.assertIn("exit 127", verdict)

    def test_network_container_down(self):
        f, cause, restart, verdict, nxt = run(box(), dep=("gluetun", "exited", ""))
        self.assertIn("gluetun", cause)
        self.assertIn("fix gluetun first", restart)
        self.assertIn('container_check(container="gluetun")', nxt)

    def test_hung_and_unhealthy_may_restart(self):
        f, cause, restart, _, _ = run(box(health="unhealthy", health_out="curl: (28) timeout"),
                                      cpu=[1, 1, 1], log_lines=["started"])
        self.assertTrue(restart.startswith("may help"))
        self.assertIn("curl: (28) timeout", f)

    def test_unhealthy_because_of_dependency_wont_help(self):
        _, cause, restart, _, _ = run(box(health="unhealthy"),
                                      log_lines=["upstream timed out"] * 6)
        self.assertIn("won't help", restart)


class HighCpu(unittest.TestCase):
    TOP = [("812", "97.5", "02:10:44", "/usr/lib/plexmediaserver/Plex Media Scanner --thumbnails")]

    def test_high_cpu_never_recommends_restart_and_names_the_process(self):
        f, cause, restart, verdict, _ = run(box(), cpu=[96, 98, 97], top=self.TOP, log_lines=["scanning"])
        self.assertIn("won't fix high CPU", restart)
        self.assertIn("Plex Media Scanner", f)
        self.assertIn("02:10:44", f)
        self.assertIn("98%", verdict)

    def test_limit_relative(self):
        """55% is high for a container capped at half a core, and throttling is reported."""
        f, cause, restart, _, _ = run(box(nano=500_000_000), cpu=[51, 55, 53], top=self.TOP,
                                      log_lines=["x"], throttled=0.9)
        self.assertIn("0.5-core limit", f)
        self.assertIn("throttled in 90%", f)
        self.assertIn("won't fix high CPU", restart)

    def test_retry_loop(self):
        _, cause, restart, _, _ = run(box(), cpu=[80, 81, 74], top=self.TOP,
                                      log_lines=["retry 3: upstream timed out, reconnecting"] * 50)
        self.assertIn("retry loop", cause)
        self.assertNotIn("stopgap", restart)

    def test_spike(self):
        _, cause, _, _, _ = run(box(), cpu=[95, 4, 3], top=self.TOP, log_lines=["x"])
        self.assertIn("spike", cause)

    def test_startup(self):
        _, cause, _, _, _ = run(box(up=120), cpu=[90, 92, 91], top=self.TOP, log_lines=["migrating"])
        self.assertIn("startup", cause)

    def test_silent_loop_allows_stopgap(self):
        _, cause, restart, _, _ = run(box(), cpu=[99, 99, 99], top=self.TOP, log_lines=[])
        self.assertIn("no log output", cause)
        self.assertIn("stopgap", restart)


class Helpers(unittest.TestCase):
    def test_masked_counts_groups_numbers(self):
        rows = cc.masked_counts(["retry 1 failed", "retry 2 failed", "boom"])
        self.assertEqual(rows[0], (2, "retry N failed"))

    def test_squeeze(self):
        self.assertEqual(cc.squeeze(["a", "a", "a", "b"]), ["a", "  [same line 2 more times]", "b"])

    def test_limit_cores(self):
        self.assertEqual(cc.limit_cores({"NanoCpus": 1_500_000_000}), 1.5)
        self.assertEqual(cc.limit_cores({"CpuQuota": 50000, "CpuPeriod": 100000}), 0.5)
        self.assertIsNone(cc.limit_cores({}))


if __name__ == "__main__":
    unittest.main()
