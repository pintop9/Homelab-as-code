"""Tests for scripts/deploy_health.py and the health check + rollback in scripts/pi-deploy.sh.

The pi-deploy.sh tests run the real script against a local "GitHub" (a bare repo) with fake
docker, systemctl, sudo and curl on PATH: nothing touches Docker, systemd or Telegram.
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("deploy_health", SCRIPTS / "deploy_health.py")
dh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dh)


def c(status="running", health="", restarts=0, id_="a"):
    return {"id": id_, "status": status, "health": health, "exit": 1, "restarts": restarts}


def snap(bot=None, **containers):
    return {"containers": containers, "bot": bot}


def ev(before, first, now, **kw):
    kw.setdefault("check_containers", True)
    kw.setdefault("check_bot", False)
    return dh.evaluate(before, first, now, **kw)


class Evaluate(unittest.TestCase):
    def test_everything_back_up_is_healthy(self):
        before = snap(web=c(), db=c(health="healthy"))
        self.assertEqual(ev(before, before, before), ([], []))

    def test_container_that_stopped_is_a_problem(self):
        before = snap(web=c())
        problems, _ = ev(before, before, snap(web=c(status="exited")))
        self.assertEqual(problems, ["web: exited (exit code 1)"])

    def test_gone_restarting_and_unhealthy_are_problems(self):
        before = snap(a=c(), b=c(), d=c())
        now = snap(b=c(status="restarting"), d=c(health="unhealthy"))
        problems, _ = ev(before, before, now)
        self.assertEqual([p.split(":")[0] for p in problems], ["a", "b", "d"])

    def test_container_already_down_before_is_left_out(self):
        # e.g. qBittorrent that the owner stopped on purpose
        before = snap(qbittorrent=c(status="exited"), sick=c(health="unhealthy"))
        now = snap(qbittorrent=c(status="exited"), sick=c(status="exited"))
        self.assertEqual(ev(before, before, now), ([], []))

    def test_paused_counts_as_up(self):
        before = snap(bazarr=c(status="paused"))
        self.assertEqual(ev(before, before, snap(bazarr=c(status="running"))), ([], []))
        self.assertEqual(ev(snap(bazarr=c()), snap(bazarr=c()), snap(bazarr=c(status="paused"))), ([], []))

    def test_health_starting_is_pending_not_a_problem(self):
        before = snap(plex=c(health="healthy"))
        self.assertEqual(ev(before, before, snap(plex=c(health="starting"))),
                         ([], ["plex: health check still starting"]))

    def test_crash_loop_seen_by_restart_count(self):
        before = snap(web=c())
        first = snap(web=c(restarts=0, id_="new"))
        self.assertEqual(ev(before, first, snap(web=c(restarts=1, id_="new"))), ([], []))   # once is ok
        problems, _ = ev(before, first, snap(web=c(restarts=3, id_="new")))
        self.assertEqual(problems, ["web: restarted 3× since the update"])

    def test_recreated_container_gets_a_new_baseline(self):
        before = snap(web=c())
        first = snap(web=c(restarts=5, id_="old"))
        self.assertEqual(ev(before, first, snap(web=c(restarts=0, id_="new"))), ([], []))

    def test_ignored_containers_are_skipped(self):
        before = snap(pihole=c())
        self.assertEqual(ev(before, before, snap(), ignore=frozenset({"pihole"})), ([], []))

    def test_containers_not_checked_when_not_asked(self):
        before = snap(web=c())
        self.assertEqual(ev(before, before, snap(), check_containers=False), ([], []))

    def test_bot(self):
        up = {"state": "active", "restarts": 0, "pid": "1"}
        before = snap(bot=up)
        kw = dict(check_containers=False, check_bot=True)
        self.assertEqual(ev(before, before, snap(bot=up), **kw), ([], []))
        self.assertEqual(ev(before, before, snap(bot={**up, "state": "failed"}), **kw)[0], ["bot: failed"])
        self.assertEqual(ev(before, before, snap(bot={**up, "state": "activating"}), **kw)[1], ["bot: starting"])
        self.assertEqual(ev(before, before, snap(bot={**up, "restarts": 1}), **kw)[0],
                         ["bot: crashed and restarted 1× since the update"])

    def test_bot_off_before_only_matters_when_the_deploy_restarted_it(self):
        before = snap(bot={"state": "inactive", "restarts": 0, "pid": "0"})
        now = snap(bot={"state": "inactive", "restarts": 0, "pid": "0"})
        kw = dict(check_containers=False, check_bot=True)
        self.assertEqual(ev(before, before, now, **kw), ([], []))
        self.assertEqual(ev(before, before, now, bot_required=True, **kw)[0], ["bot: inactive"])

    def test_docker_down_after_the_update_is_a_problem_but_the_bot_is_still_checked(self):
        up = {"state": "active", "restarts": 0, "pid": "1"}
        before = snap(bot=up, web=c())
        now = {**snap(bot={**up, "state": "failed"}), "docker_error": "Cannot connect"}
        problems, _ = ev(before, before, now, check_bot=True)
        self.assertEqual(problems, ["docker: not answering (Cannot connect)", "bot: failed"])

    def test_docker_down_before_the_update_skips_containers_only(self):
        up = {"state": "active", "restarts": 0, "pid": "1"}
        before = {**snap(bot=up), "docker_error": "Cannot connect"}
        self.assertEqual(ev(before, before, {**snap(bot=up), "docker_error": "x"}, check_bot=True), ([], []))

    def test_snapshot_keeps_the_bot_when_docker_fails(self):
        orig_c, orig_b = dh.containers, dh.bot

        def boom(_):
            raise RuntimeError("docker ps: Cannot connect")
        dh.containers, dh.bot = boom, (lambda _: {"state": "active", "restarts": 0, "pid": "1"})
        try:
            s = dh.snapshot("/x", "gsbot")
        finally:
            dh.containers, dh.bot = orig_c, orig_b
        self.assertEqual(s["containers"], {})
        self.assertIn("Cannot connect", s["docker_error"])
        self.assertEqual(s["bot"]["state"], "active")

    def test_bot_state_that_cant_be_read_is_not_healthy(self):
        up = {"state": "active", "restarts": 0, "pid": "1"}
        unknown = {"state": "unknown", "error": "Failed to connect to bus", "restarts": 0, "pid": "0"}
        problems, pending = ev(snap(bot=up), snap(bot=up), snap(bot=unknown), check_containers=False,
                               check_bot=True)
        self.assertEqual(problems, [])
        self.assertEqual(pending, ["bot: couldn't read its state (Failed to connect to bus)"])

    def test_bot_probe_that_fails_is_unknown_not_missing(self):
        orig = dh.run

        def fails(cmd, timeout=30):
            raise RuntimeError("systemctl show: Failed to connect to bus")

        def missing(cmd, timeout=30):
            raise FileNotFoundError("systemctl")
        try:
            dh.run = fails
            self.assertEqual(dh.bot("gsbot")["state"], "unknown")
            self.assertIn("Failed to connect", dh.bot("gsbot")["error"])
            dh.run = missing
            self.assertIsNone(dh.bot("gsbot"))
        finally:
            dh.run = orig

    def test_check_cant_tell_when_the_bot_stays_unreadable(self):
        up = {"state": "active", "restarts": 0, "pid": "1"}
        unknown = {"state": "unknown", "error": "x", "restarts": 0, "pid": "0"}
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "before.json").write_text(json.dumps(snap(bot=up)))
        orig = dh.snapshot
        dh.snapshot = lambda *_: snap(bot=unknown)
        try:
            rc = dh.main(["check", str(tmp / "before.json"), "--project-dir", str(tmp), "--bot",
                          "--wait", "0.2", "--interval", "0.05"])
        finally:
            dh.snapshot = orig
        self.assertEqual(rc, 2)

    def test_no_bot_installed_is_fine(self):
        self.assertEqual(ev(snap(), snap(), snap(), check_containers=False, check_bot=True, bot_required=True),
                         ([], []))


class Images(unittest.TestCase):
    def test_lists_images_of_containers_that_were_up(self):
        before = snap(plex={**c(), "image": "sha256:aa", "ref": "plexinc/pms-docker:latest"},
                      qbit={**c(status="exited"), "image": "sha256:bb", "ref": "qbit:latest"},
                      pihole={**c(), "image": "sha256:cc", "ref": "pihole:2025"},
                      odd={**c(), "image": "sha256:dd", "ref": "sha256:dd"})
        self.assertEqual(dh.images_before(before, frozenset({"pihole"})),
                         ["sha256:aa plexinc/pms-docker:latest"])


class Services(unittest.TestCase):
    def test_lists_services_that_were_up(self):
        before = snap(web={**c(), "service": "web"}, old={**c(status="exited"), "service": "extra"},
                      dns={**c(), "service": "pihole"}, x={**c(), "service": ""})
        self.assertEqual(dh.services_before(before, frozenset({"pihole"})), ["web"])

    def test_unknown_when_docker_did_not_answer_before(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "b.json").write_text(json.dumps({**snap(), "docker_error": "x"}))
        self.assertEqual(dh.main(["services", str(tmp / "b.json")]), 2)


class Inventory(unittest.TestCase):
    def test_a_container_that_disappears_mid_inventory_is_skipped(self):
        calls = []

        def fake_run(cmd, timeout=30):
            calls.append(cmd)
            if cmd[:2] == ["docker", "ps"]:
                return "a\nb\n"
            if cmd == ["docker", "inspect", "a", "b"] or cmd == ["docker", "inspect", "b"]:
                raise RuntimeError("No such object: b")
            return json.dumps([{"Id": "a", "Name": "/web", "State": {"Status": "running"},
                                "Config": {"Image": "web:1", "Labels": {dh.WORKDIR_LABEL: "/repo"}},
                                "Image": "sha256:aa"}])
        orig = dh.run
        dh.run = fake_run
        try:
            found = dh.containers("/repo")
        finally:
            dh.run = orig
        self.assertEqual(list(found), ["web"])
        self.assertEqual(found["web"]["ref"], "web:1")


class Watch(unittest.TestCase):
    def run_watch(self, samples, wait=100, streak=3):
        it = iter(samples)
        t = [0.0]

        def sleep(s):
            t[0] += s

        last = [None]

        def sample():
            last[0] = next(it, last[0])
            return last[0]

        return dh.watch(samples[0] if samples else snap(), sample, wait=wait, interval=10, streak=streak,
                        sleep=sleep, clock=lambda: t[0], check_containers=True, check_bot=False)

    def test_healthy_after_a_clean_streak(self):
        ok = snap(web=c())
        self.assertEqual(self.run_watch([ok, ok, ok, ok]), (True, [], []))

    def test_short_blip_is_forgiven(self):
        ok, down = snap(web=c()), snap(web=c(status="exited"))
        self.assertEqual(self.run_watch([ok, down, ok, ok, ok]), (True, [], []))

    def test_problem_that_stays_fails(self):
        ok, down = snap(web=c()), snap(web=c(status="exited"))
        healthy, problems, _ = self.run_watch([ok, down, down, down])
        self.assertFalse(healthy)
        self.assertEqual(problems, ["web: exited (exit code 1)"])

    def test_slow_health_check_is_only_a_warning(self):
        ok, starting = snap(plex=c(health="healthy")), snap(plex=c(health="starting"))
        healthy, problems, warnings = self.run_watch([ok] + [starting] * 20, wait=50)
        self.assertTrue(healthy)
        self.assertEqual(problems, [])
        self.assertEqual(warnings, ["plex: health check still starting after 50s"])


# ---------------------------------------------------------------- pi-deploy.sh, end to end

FAKE_DOCKER = r'''#!/usr/bin/env python3
"""Fake docker: containers live in $FAKE_STATE; `compose up` sets "web" from the compose file."""
import json, os, sys
state_path = os.environ["FAKE_STATE"]
st = json.load(open(state_path))
a = sys.argv[1:]
def save(): json.dump(st, open(state_path, "w"))
if a[:1] == ["compose"]:
    files = [a[i + 1] for i, x in enumerate(a) if x == "-f"]
    if "config" in a:
        if "--services" in a: print("web\nextra")   # extra: a profile that isn't turned on
        elif "--format" in a: print("{}")
        sys.exit(0)
    if "up" in a:
        text = open(files[0]).read()
        broken = "# broken" in text
        st["web"] = {"status": "exited" if broken else "running", "id": str(st.get("n", 0))}
        st["n"] = st.get("n", 0) + 1
        st.setdefault("log", []).append("up broken" if broken else "up ok")
        named = [x for x in a[a.index("up") + 1:] if not x.startswith("-") and x != "never"]
        st.setdefault("ups", []).append(named)
        save()
        if "# upfail" in text or os.environ.get("FAKE_UPFAIL_ALWAYS"):
            print("Error response from daemon: something failed"); sys.exit(1)
    sys.exit(0)
if a[:1] == ["ps"]:
    if "--filter" in a: sys.exit(0)
    print("\n".join(v["id"] + "x" for k, v in st.items() if isinstance(v, dict)))
    sys.exit(0)
if a[:1] == ["inspect"]:
    if a[1] == "-f":
        if "NetworkMode" in a[2]: print("bridge"); sys.exit(0)
        sys.exit(1)
    out = []
    for k, v in st.items():
        if isinstance(v, dict) and v["id"] + "x" in a[1:]:
            out.append({"Id": v["id"], "Name": "/" + k, "RestartCount": 0,
                        "State": {"Status": v["status"], "ExitCode": 1},
                        "Config": {"Labels": {"com.docker.compose.project.working_dir": os.environ["FAKE_DIR"],
                                              "com.docker.compose.service": k}}})
    print(json.dumps(out)); sys.exit(0 if out else 1)
sys.exit(0)
'''

FAKE_SYSTEMCTL = r'''#!/usr/bin/env bash
# Fake systemctl: the bot is active unless the checkout's bot.py says CRASH
f="$FAKE_DIR/scripts/gsbot/bot.py"
case "$1" in
  show) if [[ "$*" == *ActiveEnterTimestamp* ]]; then echo "${FAKE_BOT_STARTED:-}"; exit 0; fi
        if grep -qE 'CRASH|FAILSTART' "$f"; then s=failed; else s=active; fi
        printf 'LoadState=loaded\nActiveState=%s\nNRestarts=0\nMainPID=1\n' "$s" ;;
  is-active) [[ -n "${FAKE_BOT_STARTED:-}" ]] && exit 0   # restarted by hand, still up when asked
             grep -qE 'CRASH|FAILSTART' "$f" && exit 3; exit 0 ;;
  restart) echo restart >> "$FAKE_LOG"; grep -q FAILSTART "$f" && exit 1; exit 0 ;;
  *) exit 1 ;;
esac
'''

FAKE_CURL = r'''#!/usr/bin/env bash
for x in "$@"; do [[ "$x" == text=* ]] && printf '%s\n---\n' "${x#text=}" >> "$FAKE_TG"; done
exit 0
'''


@unittest.skipUnless(shutil.which("git") and shutil.which("bash"), "needs git and bash")
class PiDeployRollback(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                    "GIT_COMMITTER_EMAIL": "t@t", "XDG_STATE_HOME": str(self.tmp / "state"),
                    "BOT_PYTHON": "python3", "PI_DEPLOY_HEALTH_WAIT": "3", "PI_DEPLOY_HEALTH_INTERVAL": "0.1"}
        self.env.pop("PI_DEPLOY_HEALTH", None)
        bin_ = self.tmp / "bin"
        bin_.mkdir()
        for name, body in (("docker", FAKE_DOCKER), ("systemctl", FAKE_SYSTEMCTL), ("curl", FAKE_CURL),
                           ("sudo", '#!/usr/bin/env bash\n[[ "$1" == -n ]] && shift\nexec "$@"\n')):
            (bin_ / name).write_text(body)
            (bin_ / name).chmod(0o755)
        self.env["PATH"] = f"{bin_}:{os.environ['PATH']}"
        self.origin = self.tmp / "origin.git"
        self.work = self.tmp / "work"
        self.pi = self.tmp / "pi"
        self.git("init", "-q", "--bare", "-b", "main", str(self.origin))
        self.git("clone", "-q", str(self.origin), str(self.work))
        self.git("-C", str(self.work), "checkout", "-q", "-b", "main")
        (self.work / "scripts" / "gsbot").mkdir(parents=True)
        for f in ("pi-deploy.sh", "deploy_health.py"):
            shutil.copy(SCRIPTS / f, self.work / "scripts" / f)
        self.commit("first", compose="services: {web: {}}\n", bot="print('hi')\n")
        self.git("clone", "-q", str(self.origin), str(self.pi))
        (self.pi / "scripts" / "gsbot" / ".env").write_text("TELEGRAM_BOT_TOKEN=x\nTELEGRAM_ALLOWED_USER_ID=1\n")
        self.state = self.tmp / "docker.json"
        self.state.write_text(json.dumps({"web": {"status": "running", "id": "w0"}}))
        self.env.update(FAKE_STATE=str(self.state), FAKE_DIR=str(self.pi), FAKE_LOG=str(self.tmp / "log"),
                        FAKE_TG=str(self.tmp / "tg"))
        self.good = self.git("-C", str(self.pi), "rev-parse", "HEAD")

    def git(self, *args):
        return subprocess.run(["git", *args], env=self.env, check=True, capture_output=True,
                              text=True).stdout.strip()

    def commit(self, msg, compose=None, bot=None):
        if compose is not None:
            (self.work / "docker-compose.yml").write_text(compose)
        if bot is not None:
            (self.work / "scripts" / "gsbot" / "bot.py").write_text(bot)
        self.git("-C", str(self.work), "add", "-A")
        self.git("-C", str(self.work), "commit", "-q", "-m", msg)
        self.git("-C", str(self.work), "push", "-q", "origin", "main")
        return self.git("-C", str(self.work), "rev-parse", "HEAD")

    def deploy(self, **env):
        return subprocess.run(["bash", str(self.pi / "scripts" / "pi-deploy.sh")], cwd=self.pi,
                              env={**self.env, "PI_REPO_DIR": str(self.pi), **env},
                              capture_output=True, text=True, timeout=120)

    def head(self):
        return self.git("-C", str(self.pi), "rev-parse", "HEAD")

    def state_file(self, name):
        p = self.tmp / "state" / name
        return p.read_text().strip() if p.exists() else ""

    def telegram(self):
        p = self.tmp / "tg"
        return p.read_text() if p.exists() else ""

    def test_healthy_update_is_kept_and_recorded_as_good(self):
        new = self.commit("fine", compose="services: {web: {image: x}}\n")
        r = self.deploy()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(), new)
        self.assertIn("health check passed", r.stdout)
        self.assertEqual(self.state_file("pi-deploy-good"), new)
        self.assertEqual(list((self.tmp / "state").glob("pi-deploy-before-*")), [])

    def test_broken_containers_roll_back_once_and_tell(self):
        bad = self.commit("break web", compose="services: {web: {}}  # broken\n")
        r = self.deploy()
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertEqual(self.head(), self.good)
        self.assertEqual(self.state_file("pi-deploy-rejected"), bad)
        self.assertEqual(self.state_file("pi-deploy-applied"), self.good)
        self.assertEqual(self.state_file("pi-deploy-good"), self.good)
        self.assertEqual(json.loads(self.state.read_text())["log"], ["up broken", "up ok"])
        tg = self.telegram()
        self.assertIn(f"rolled back to {self.good[:7]}", tg)
        self.assertIn("web: exited", tg)
        self.assertIn("Back to healthy", tg)

        # no loop: the same commit isn't deployed again, and nothing more is sent
        r = self.deploy()
        self.assertEqual(r.returncode, 3)
        self.assertIn("waiting for a newer commit", r.stdout)
        self.assertEqual(json.loads(self.state.read_text())["log"], ["up broken", "up ok"])
        self.assertEqual(self.telegram(), tg)

        # a fix on main is deployed normally
        fixed = self.commit("fix web", compose="services: {web: {}}\n")
        r = self.deploy()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(), fixed)

    def test_rollback_starts_only_what_ran_before(self):
        self.commit("break web", compose="services: {web: {}}  # broken\n")
        r = self.deploy()
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertEqual(json.loads(self.state.read_text())["ups"][-1], ["web"])   # not "extra"

    def test_rollback_whose_compose_up_fails_is_not_called_healthy(self):
        self.commit("break web", compose="services: {web: {}}  # broken\n")
        r = self.deploy(FAKE_UPFAIL_ALWAYS="1")   # every `up` errors, the rollback's too
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        tg = self.telegram()
        self.assertIn("rollback didn't fully go through", tg)
        self.assertNotIn("Back to healthy", tg)
        self.assertEqual(self.state_file("pi-deploy-good"), "")

    def test_bot_restarted_by_hand_is_still_checked(self):
        self.commit("bot crashes", bot="print('hi')  # CRASH\n")
        r = self.deploy(FAKE_BOT_STARTED="2099-01-01 00:00:00 UTC")   # started after HEAD moved
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertEqual(self.head(), self.good)
        self.assertIn("bot: failed", self.telegram())
        self.assertEqual((self.tmp / "log").read_text().split(), ["restart"])   # only the rollback's

    def test_bot_that_dies_after_restart_rolls_back(self):
        self.commit("bot crashes", bot="print('hi')  # CRASH\n")
        r = self.deploy()
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertEqual(self.head(), self.good)
        self.assertIn("bot: failed", self.telegram())
        self.assertEqual((self.tmp / "log").read_text().split(), ["restart", "restart"])

    def test_bot_restart_that_fails_rolls_back(self):
        self.commit("bot won't start", bot="print('hi')  # FAILSTART\n")
        r = self.deploy()
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertEqual(self.head(), self.good)
        self.assertIn("Back to healthy", self.telegram())

    def test_compose_that_fails_halfway_and_breaks_a_container_rolls_back(self):
        self.commit("break web, compose errors", compose="services: {web: {}}  # broken # upfail\n")
        r = self.deploy()
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertEqual(self.head(), self.good)
        self.assertIn("docker compose up failed", self.telegram())
        self.assertIn("Back to healthy", self.telegram())
        # the whole compose output is kept on the Pi, and the message says where
        saved = self.state_file("pi-deploy-compose-error.log")
        self.assertIn("docker compose up failed on", saved)
        self.assertGreater(len(saved.splitlines()), 1)
        self.assertIn("pi-deploy-compose-error.log", self.telegram())
        self.assertIn("compose: ", r.stdout)

    def test_retry_after_a_crash_compares_with_the_first_snapshot(self):
        # a first try took the snapshot, pulled and broke web, then the Pi lost power before the end
        state = self.tmp / "state"
        state.mkdir()
        snapshot = subprocess.run(["python3", str(SCRIPTS / "deploy_health.py"), "snapshot", "--project-dir",
                                   str(self.pi)], env=self.env, capture_output=True, text=True, check=True).stdout
        (state / f"pi-deploy-before-{self.good}.json").write_text(snapshot)
        (state / "pi-deploy-applied").write_text(self.good)
        self.commit("break web", compose="services: {web: {}}  # broken\n")
        self.git("-C", str(self.pi), "pull", "-q", "--ff-only")
        self.state.write_text(json.dumps({"web": {"status": "exited", "id": "w1"}}))
        r = self.deploy()
        self.assertIn("first try", r.stdout)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertEqual(self.head(), self.good)
        self.assertEqual(list(state.glob("pi-deploy-before-*")), [])

    def test_report_mode_tells_but_keeps_the_update(self):
        bad = self.commit("break web", compose="services: {web: {}}  # broken\n")
        r = self.deploy(PI_DEPLOY_HEALTH="report")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(), bad)
        self.assertIn("nothing was rolled back", self.telegram())
        self.assertEqual(self.state_file("pi-deploy-good"), "")

    def test_off_skips_the_check_and_deploys_a_rolled_back_commit(self):
        bad = self.commit("break web", compose="services: {web: {}}  # broken\n")
        self.assertEqual(self.deploy().returncode, 3)
        r = self.deploy(PI_DEPLOY_HEALTH="off")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(), bad)
        self.assertNotIn("health check", r.stdout)

    def test_setting_can_live_in_the_repos_env(self):
        (self.pi / ".env").write_text("PI_DEPLOY_HEALTH=off\n")
        bad = self.commit("break web", compose="services: {web: {}}  # broken\n")
        r = self.deploy()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(), bad)

    def test_docs_only_change_runs_no_check(self):
        (self.work / "notes.md").write_text("x")
        self.commit("docs")
        r = self.deploy()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("health check", r.stdout)


if __name__ == "__main__":
    unittest.main()
