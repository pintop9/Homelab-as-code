"""Which actions each row gets, how careful they are, and how they run. No Textual needed."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from picc import parsers as P
from picc import source as S
from picc.actions import CRITICAL, DANGEROUS, NORMAL, actions_for
from picc.model import Container, Job, Listener, Service
from picc.source import LiveSource, Result


def ids(acts):
    return [a.id for a in acts]


class Choices(unittest.TestCase):
    def test_container(self):
        running = Container("sonarr", "img", "running", "Up 1 hour")
        self.assertEqual(ids(actions_for("container", running)), ["restart", "stop", "logs"])
        stopped = Container("sonarr", "img", "exited", "Exited (1) 1 hour ago")
        self.assertEqual(ids(actions_for("container", stopped)), ["start", "logs"])
        restart = actions_for("container", running)[0]
        self.assertEqual(restart.command, "docker restart sonarr")
        self.assertEqual(restart.risk, NORMAL)
        self.assertFalse(restart.root)          # docker group, no sudo

    def test_stop_hint_does_not_promise_a_reboot_fix(self):
        # unless-stopped containers stay stopped after a reboot once you stop them
        stop = actions_for("container", Container("pihole", "img", "running", "Up"))[1]
        self.assertEqual(stop.id, "stop")
        self.assertIn("even after a reboot", stop.hint)

    def test_critical_and_dangerous(self):
        pihole = actions_for("container", Container("pihole", "img", "running", "Up"))
        self.assertEqual({a.id: a.risk for a in pihole}["restart"], CRITICAL)
        self.assertIn("DNS", pihole[0].warning)
        docker = {a.id: a for a in actions_for("service", Service("docker.service", "loaded", "active", "running", ""))}
        self.assertEqual(docker["restart"].risk, CRITICAL)
        self.assertEqual(docker["stop"].risk, DANGEROUS)       # stops every container
        ssh = {a.id: a for a in actions_for("service", Service("ssh.service", "loaded", "active", "running", ""))}
        self.assertEqual(ssh["stop"].risk, DANGEROUS)           # could lock you out
        self.assertEqual(ssh["restart"].risk, CRITICAL)

    def test_service(self):
        failed = Service("seedbox-sync.service", "loaded", "failed", "failed", "")
        acts = {a.id: a for a in actions_for("service", failed)}
        self.assertEqual(list(acts), ["start", "reset", "logs"])
        self.assertTrue(acts["start"].root)
        self.assertEqual(acts["reset"].command, "systemctl reset-failed seedbox-sync.service")
        self.assertIn("journalctl -u seedbox-sync.service -f", acts["logs"].command)

    def test_names_are_quoted(self):
        odd = Container("bad; rm -rf /", "img", "running", "Up")
        self.assertEqual(actions_for("container", odd)[0].command, "docker restart 'bad; rm -rf /'")

    def test_timer(self):
        j = Job("timer", "seedbox-sync", "every 10min", command="seedbox-sync.service", source="/etc/systemd/system/x")
        acts = {a.id: a for a in actions_for("job", j)}
        self.assertEqual(list(acts), ["run", "pause", "logs"])
        self.assertEqual(acts["run"].command, "systemctl start seedbox-sync.service")
        self.assertEqual(acts["pause"].command, "systemctl disable --now seedbox-sync.timer")
        j.paused = True
        acts = {a.id: a for a in actions_for("job", j)}
        self.assertEqual(acts["resume"].command, "systemctl enable --now seedbox-sync.timer")
        hook = Service("pi-github-webhook.service", "loaded", "active", "running", "")
        self.assertEqual({a.id: a.risk for a in actions_for("service", hook)}["stop"], CRITICAL)

    def test_cron(self):
        root_job = Job("cron", "maint.sh", "every Sunday", command="/opt/maint.sh >> /x.log 2>&1",
                       source="crontab of root", user="root", line="0 3 * * 0 /opt/maint.sh >> /x.log 2>&1")
        acts = {a.id: a for a in actions_for("job", root_job, me="pi")}
        self.assertEqual(list(acts), ["run", "pause"])
        self.assertTrue(acts["run"].root)
        self.assertIn("nohup sh -c", acts["run"].command)
        self.assertEqual(acts["pause"].edit_cron, ("root", root_job.line, True))
        mine = Job("cron", "check.sh", "x", command="/home/pi/check.sh", source="crontab of pi", user="pi")
        self.assertFalse({a.id: a for a in actions_for("job", mine, me="pi")}["run"].root)
        system = Job("cron", "e2scrub", "x", command="/sbin/e2scrub_all", source="/etc/cron.d/e2scrub_all", user="root")
        self.assertEqual(ids(actions_for("job", system, me="pi")), ["run"])   # /etc files aren't edited

    def test_cron_run_now_keeps_pipes_and_redirects(self):
        """The job's command goes to `sh -c` as one quoted script, so the inner shell still runs its
        pipes and redirections (and nothing in it can break out of the quoting)."""
        from picc.source import LocalRunner
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "out.txt"
            cmd = f"echo one two | tr a-z A-Z > {out} && echo 'it''s done' >> {out}"
            j = Job("cron", "x", "x", command=cmd, source="crontab of me", user="me")
            run = actions_for("job", j, me="me")[0]
            self.assertEqual(LocalRunner().run(run.command, timeout=10).rc, 0)
            for _ in range(50):
                if out.exists() and "done" in out.read_text():
                    break
                import time
                time.sleep(0.05)
            self.assertEqual(out.read_text(), "ONE TWO\nits done\n")

    def test_listener_and_read_only(self):
        self.assertEqual(ids(actions_for("listener", Listener("tcp", "0.0.0.0", 53, owner="pihole"))), ["goto"])
        self.assertEqual(actions_for("listener", Listener("tcp", "0.0.0.0", 9, owner="")), [])
        running = Container("sonarr", "img", "running", "Up")
        self.assertEqual(ids(actions_for("container", running, read_only=True)), ["logs"])


class Crontab(unittest.TestCase):
    TAB = "MAILTO=\"\"\n*/5 * * * * /home/pi/check.sh\n0 3 * * 0 /opt/maint.sh\n"

    def test_pause_resume_roundtrip(self):
        paused = P.set_cron_paused(self.TAB, "0 3 * * 0 /opt/maint.sh", True)
        self.assertIn(P.PAUSED_MARK + "0 3 * * 0 /opt/maint.sh", paused)
        self.assertIn("*/5 * * * * /home/pi/check.sh\n", paused)        # other lines untouched
        jobs = P.parse_crontab(paused, "crontab of pi", "pi", False)
        maint = next(j for j in jobs if j.name == "maint.sh")
        self.assertTrue(maint.paused)
        self.assertEqual(maint.next_run, "paused")
        back = P.set_cron_paused(paused, maint.line, False)
        self.assertEqual(back, self.TAB)

    def test_changed_crontab_is_refused(self):
        with self.assertRaises(LookupError):
            P.set_cron_paused(self.TAB, "0 4 * * * /gone.sh", True)


class Timers(unittest.TestCase):
    def test_paused_timer_still_listed(self):
        show = ("Id=pi-auto-update.timer\nUnit=pi-auto-update.service\n"
                "FragmentPath=/etc/systemd/system/pi-auto-update.timer\n"
                "TimersMonotonic={ OnUnitActiveUSec=5min ; next_elapse=0 }\nActiveState=inactive\n"
                "UnitFileState=disabled\n\n"
                "Id=apt-daily.timer\nUnit=apt-daily.service\nFragmentPath=/lib/systemd/system/apt-daily.timer\n"
                "ActiveState=inactive\n")
        jobs = {j.name: j for j in P.timer_jobs("[]", show)}
        self.assertIn("pi-auto-update", jobs)          # yours: kept so you can resume it
        self.assertNotIn("apt-daily", jobs)            # the system's own: not added
        pa = jobs["pi-auto-update"]
        self.assertTrue(pa.paused)
        self.assertEqual(pa.next_run, "paused")
        self.assertEqual(pa.command, "pi-auto-update.service")


class FakeRunner:
    label = "fake"

    def __init__(self, answers=None):
        self.answers = answers or {}
        self.calls = []

    def run(self, cmd, timeout=15, input=None):
        self.calls.append((cmd, input))
        for prefix, res in self.answers.items():
            if cmd.startswith(prefix):
                return res
        return Result(0, "")


class Perform(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.log = mock.patch.object(S, "LOG_FILE", Path(self.tmp.name) / "actions.log")
        self.log.start()

    def tearDown(self):
        self.log.stop()
        self.tmp.cleanup()

    def source(self, runner):
        src = LiveSource(runner)
        src._who = ("pi", False)
        return src

    def test_root_actions_use_sudo_and_are_logged(self):
        runner = FakeRunner()
        src = self.source(runner)
        act = {a.id: a for a in actions_for("service", Service("gsbot.service", "loaded", "active", "running", ""))}
        self.assertEqual(src.perform(act["restart"]).rc, 0)
        self.assertEqual(runner.calls[-1][0], "sudo -n systemctl restart gsbot.service")
        logged = S.LOG_FILE.read_text()
        self.assertIn("rc=0  sudo -n systemctl restart gsbot.service", logged)
        docker = actions_for("container", Container("sonarr", "img", "running", "Up"))[0]
        src.perform(docker)
        self.assertEqual(runner.calls[-1][0], "docker restart sonarr")

    def test_action_log_is_private(self):
        import os
        import stat
        S.LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        S.LOG_FILE.write_text("old entry\n")
        os.chmod(S.LOG_FILE, 0o644)                    # as an older picc would have left it
        src = self.source(FakeRunner())
        src.perform(actions_for("container", Container("sonarr", "img", "running", "Up"))[0])
        self.assertEqual(stat.S_IMODE(S.LOG_FILE.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(S.LOG_FILE.parent.stat().st_mode), 0o700)
        self.assertTrue(S.LOG_FILE.read_text().startswith("old entry\n"))

    def test_password_needed_is_recognised(self):
        r = Result(1, "", "sudo: a password is required")
        self.assertTrue(S.needs_password(r))
        self.assertIn("password", S.action_error(r))
        self.assertFalse(S.needs_password(Result(1, "", "Unit foo.service not found.")))

    def test_cron_pause_rewrites_the_crontab(self):
        tab = "*/5 * * * * /home/pi/check.sh\n0 3 * * 0 /opt/maint.sh\n"
        runner = FakeRunner({"sudo -n crontab -u root -l": Result(0, tab)})
        src = self.source(runner)
        job = Job("cron", "maint.sh", "x", command="/opt/maint.sh", source="crontab of root", user="root",
                  line="0 3 * * 0 /opt/maint.sh")
        pause = {a.id: a for a in actions_for("job", job, me="pi")}["pause"]
        self.assertEqual(src.perform(pause).rc, 0)
        cmd, written = runner.calls[-1]
        self.assertEqual(cmd, "sudo -n crontab -u root -")
        self.assertEqual(written, "*/5 * * * * /home/pi/check.sh\n" + P.PAUSED_MARK + "0 3 * * 0 /opt/maint.sh\n")

    def test_cron_line_gone(self):
        runner = FakeRunner({"crontab -l": Result(0, "* * * * * /other\n")})
        src = self.source(runner)
        job = Job("cron", "x", "x", command="/x", source="crontab of pi", user="pi", line="0 1 * * * /x")
        pause = {a.id: a for a in actions_for("job", job, me="pi")}["pause"]
        r = src.perform(pause)
        self.assertNotEqual(r.rc, 0)
        self.assertIn("refresh", r.err)
        self.assertEqual(len(runner.calls), 1)          # nothing written


if __name__ == "__main__":
    unittest.main()
