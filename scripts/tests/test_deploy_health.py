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
import time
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

    def test_a_service_the_update_removed_may_be_gone(self):
        before = snap(web={**c(), "service": "web"}, old={**c(), "service": "old"}, db={**c(), "service": "db"})
        now = snap(web={**c(), "service": "web"})
        self.assertEqual(ev(before, before, now, removed=frozenset({"old"}))[0],
                         ["db: gone (it was running before the update)"])

    def test_a_removed_services_name_taken_over_is_still_checked(self):
        # the service was renamed, its container_name kept: the new one must run
        before = snap(web={**c(), "service": "old"})
        now = snap(web={**c(status="exited"), "service": "new"})
        self.assertEqual(ev(before, before, now, removed=frozenset({"old"}))[0], ["web: exited (exit code 1)"])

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

    def test_a_bot_in_rescue_mode_is_not_healthy(self):
        up = {"state": "active", "restarts": 0, "pid": "1"}
        kw = dict(check_containers=False, check_bot=True)
        self.assertEqual(ev(snap(bot=up), snap(bot=up), snap(bot={**up, "rescue": "watchlist.py:62"}), **kw)[0],
                         ["bot: couldn't start, only its rescue mode runs (watchlist.py:62)"])

    def test_rescue_mode_is_read_from_the_bots_folder_for_its_own_process(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        with open(os.path.join(d, "rescue_state.json"), "w") as fh:
            json.dump({"active": True, "pid": 4242, "where": "watchlist.py:62"}, fh)
        orig = dh.run
        try:
            dh.run = lambda cmd, timeout=30: ("LoadState=loaded\nActiveState=active\nNRestarts=0\n"
                                              f"MainPID=4242\nWorkingDirectory={d}\n")
            self.assertEqual(dh.bot("gsbot")["rescue"], "watchlist.py:62")
            dh.run = lambda cmd, timeout=30: ("LoadState=loaded\nActiveState=active\nNRestarts=0\n"
                                              f"MainPID=99\nWorkingDirectory={d}\n")
            self.assertNotIn("rescue", dh.bot("gsbot"))          # an old file from another process
        finally:
            dh.run = orig
        with open(os.path.join(d, "rescue_state.json"), "w") as fh:
            json.dump({"active": False, "pid": 4242}, fh)
        self.assertEqual(dh.in_rescue(d, "4242"), "")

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


SLOW = {"ExitCode": -1, "Output": "Health check exceeded timeout (10s)"}
SLOW_OUT = {"ExitCode": -1, "Output": "Health check exceeded timeout (10s): connecting..."}
FAILED = {"ExitCode": 1, "Output": "HTTP Error 500"}
PASSED = {"ExitCode": 0, "Output": ""}


class TimedOut(unittest.TestCase):
    """Only a check Docker itself cut off counts, for every failure since the last good one."""
    def test_what_counts(self):
        for streak, log, want in (
                (3, [PASSED, SLOW, SLOW, SLOW], True),
                (3, [FAILED, PASSED, SLOW, SLOW_OUT, SLOW], True),   # failed once, but that was before
                (9, [SLOW] * 5, True),                               # Docker keeps only the last 5
                (3, [PASSED, SLOW, FAILED, SLOW], False),
                (3, [PASSED, SLOW, SLOW, FAILED], False),
                (4, [PASSED, SLOW, SLOW, SLOW], False),              # one failure isn't in the log
                (3, [], False),
                (0, [PASSED], False),
                (1, [{"ExitCode": -1, "Output": "OCI runtime exec failed: no such file"}], False),
                (1, [{"ExitCode": 1, "Output": "Health check exceeded timeout (10s)"}], False)):
            with self.subTest(streak=streak, log=log):
                self.assertIs(dh.timed_out({"FailingStreak": streak, "Log": log}), want)

    def test_no_health_check(self):
        self.assertIs(dh.timed_out({}), False)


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
                        sleep=sleep, clock=lambda: t[0], busy_wait=600, check_containers=True, check_bot=False)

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

    # 4 cores, so over 12 is overloaded; a sample every 10 s
    def sick(self, load, **kw):
        return {**snap(web={**c(health="unhealthy"), "timed_out": True, **kw}), "load": [load, 4]}

    BUSY = "web: couldn't be checked, its health check timed out while the Pi was too busy (load 26 on 4 cores)"

    def test_timeouts_on_an_overloaded_machine_end_as_a_warning(self):
        ok = snap(web=c(health="healthy"))
        self.assertEqual(self.run_watch([ok] + [self.sick(26)] * 100), (True, [], [self.BUSY]))

    def test_timeouts_on_a_calm_machine_or_an_unknown_load_fail(self):
        ok = snap(web=c(health="healthy"))
        for now in (self.sick(12), {**self.sick(26), "load": None}):
            self.assertEqual(self.run_watch([ok] + [now] * 9), (False, ["web: unhealthy"], []))

    def test_a_check_that_answered_badly_fails_on_an_overloaded_machine_too(self):
        ok = snap(web=c(health="healthy"))
        for now in (self.sick(26, timed_out=False), self.sick(26, status="exited"),
                    self.sick(26, status="restarting")):
            self.assertFalse(self.run_watch([ok] + [now] * 9)[0])

    def test_still_unhealthy_once_calm_fails_after_a_fresh_check_had_time_to_run(self):
        ok = snap(web=c(health="healthy"))
        self.assertEqual(self.run_watch([ok] + [self.sick(26)] * 30 + [self.sick(3)] * 20),
                         (False, ["web: unhealthy"], []))
        # healthy again 50 s after the load dropped, past the normal wait
        self.assertEqual(self.run_watch([ok] + [self.sick(26)] * 30 + [self.sick(3)] * 5 + [ok] * 5), (True, [], []))

    def test_load_that_goes_up_and_down_still_ends(self):
        ok = snap(web=c(health="healthy"))
        n = 100
        healthy, problems, warnings = self.run_watch([ok] + [self.sick(26), self.sick(3)] * n)
        self.assertEqual((healthy, problems, warnings), (True, [], [self.BUSY]))


# ---------------------------------------------------------------- pi-deploy.sh, end to end

FAKE_DOCKER = r'''#!/usr/bin/env python3
"""Fake docker: containers live in $FAKE_STATE; `compose up` sets "web" from the compose file.
A compose file with one service per line (LISTED below) also gets its service list, orphans and
missing containers handled; "# off" after a service = its profile isn't turned on."""
import json, os, re, sys
state_path = os.environ["FAKE_STATE"]
st = json.load(open(state_path))
a = sys.argv[1:]
def save(): json.dump(st, open(state_path, "w"))
def health(v):   # what `docker inspect` says about a container marked "# sick:<kind>" (SICK below)
    kind = v.get("sick")
    if not kind: return {}
    try: load = float(open(os.environ["FAKE_LOAD"] + ".now").read())
    except (KeyError, OSError): load = 0
    if v.get("calm") and load < 12: return {"Health": {"Status": v["calm"], "FailingStreak": 0, "Log": []}}
    ok, slow = {"ExitCode": 0, "Output": "ok"}, {"ExitCode": -1, "Output": "Health check exceeded timeout (10s)"}
    last = {"ExitCode": 1, "Output": "HTTP Error 500"} if kind == "badcheck" else slow
    return {"Health": {"Status": "unhealthy", "FailingStreak": 3, "Log": [ok, slow, slow, last]}}
def listed(text, every):
    return [n for n, rest in re.findall(r"^  ([\w-]+):(.*)$", text, re.M) if every or "# off" not in rest]
if a[:1] == ["compose"]:
    files = [a[i + 1] for i, x in enumerate(a) if x == "-f"]
    if "config" in a:
        # extra: a profile that isn't turned on; FAKE_SERVICES stands in for another machine's list
        if "--services" in a:
            text = sys.stdin.read() if files[0] == "-" else open(files[0]).read()
            if "# nolist" in text and "--profile" in a: sys.exit(1)
            if listed(text, True): print("\n".join(listed(text, "--profile" in a)))
            else: print(os.environ.get("FAKE_SERVICES", "web\nextra"))
        elif "--format" in a: print("{}")
        sys.exit(0)
    if "up" in a:
        text = open(files[0]).read()
        broken = "# broken" in text
        every = listed(text, True)
        if every:
            if not listed(text, False): print("no service selected"); sys.exit(1)
            if "--remove-orphans" in a:
                st = {k: v for k, v in st.items() if not isinstance(v, dict) or k in every}
            for name in every:
                if name in a and name not in st: st[name] = {"status": "running", "id": "new-" + name}
            for name in re.findall("# vanish ([a-z]+)", text): st.pop(name, None)
        if not every or "web" in every: st["web"] = {"status": "exited" if broken else "running", "id": str(st.get("n", 0))}
        for key in ("sick", "calm"):
            for value in re.findall(f"# {key}:([a-z]+)", text): st["web"][key] = value
        st["n"] = st.get("n", 0) + 1
        st.setdefault("log", []).append("up broken" if broken else "up ok")
        named = [x for x in a[a.index("up") + 1:] if not x.startswith("-") and x != "never"]
        st.setdefault("ups", []).append(named)
        st.setdefault("up_args", []).append(a[a.index("up") + 1:])
        save()
        if ("# broken" in text) == (os.environ.get("FAKE_STALL") == "new") and os.environ.get("FAKE_STALL"):
            open(state_path + ".stalled", "w").close()   # a download that never ends
            import time; time.sleep(300)
        if "# upfail" in text or os.environ.get("FAKE_UPFAIL_ALWAYS"):
            print("Error response from daemon: something failed"); sys.exit(1)
    sys.exit(0)
if a[:1] == ["ps"]:
    if "--filter" in a:
        svc = [x.split("=")[-1] for x in a if x.startswith("label=com.docker.compose.service=")]
        if svc and svc[0] in st: print(st[svc[0]]["id"] + "x")
        sys.exit(0)
    print("\n".join(v["id"] + "x" for k, v in st.items() if isinstance(v, dict)))
    sys.exit(0)
if a[:1] == ["inspect"]:
    if a[1] == "-f":
        if "NetworkMode" in a[2]: print("bridge"); sys.exit(0)
        if a[2] == "{{.State.Status}}" and a[3] in st: print(st[a[3]]["status"]); sys.exit(0)
        sys.exit(1)
    out = []
    for k, v in st.items():
        if isinstance(v, dict) and v["id"] + "x" in a[1:]:
            if v.get("sick") == "loops": v["restarts"] = v.get("restarts", 0) + 1; save()
            out.append({"Id": v["id"], "Name": "/" + k, "RestartCount": v.get("restarts", 0),
                        "State": {"Status": v["status"], "ExitCode": 1, **health(v)},
                        "Config": {"Labels": {"com.docker.compose.project.working_dir": os.environ["FAKE_DIR"],
                                              "com.docker.compose.service": k}}})
    print(json.dumps(out)); sys.exit(0 if out else 1)
if a[:2] == ["rm", "-f"]:
    st = {k: v for k, v in st.items() if not (isinstance(v, dict) and v["id"] + "x" in a[2:])}
    save()
if a[:1] == ["restart"] and a[1] == "status-page":
    code = open(os.environ["FAKE_DIR"] + "/monitoring/status/server.py").read()
    st["status-page"]["status"] = "exited" if "# broken" in code else "running"
    st.setdefault("log", []).append("restart status-page")
    save()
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

# loaded by every python3 the script starts: 4 cores, and $FAKE_LOAD's next load average at each reading
FAKE_PYTHON = r'''
import json, os
if os.environ.get("FAKE_LOAD"):
    def getloadavg(path=os.environ["FAKE_LOAD"]):
        with open(path) as fh: loads = json.load(fh)
        with open(path, "w") as fh: json.dump(loads[1:] or loads, fh)
        with open(path + ".now", "w") as fh: fh.write(str(loads[0]))
        return (loads[0], 1.0, 1.0)
    os.getloadavg, os.cpu_count = getloadavg, lambda: 4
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

    def loaded(self, *loads, **env):
        """Deploy with these load averages on 4 cores, one per reading (the last one stays)."""
        (self.tmp / "py").mkdir(exist_ok=True)
        (self.tmp / "py" / "sitecustomize.py").write_text(FAKE_PYTHON)
        (self.tmp / "load").write_text(json.dumps(loads))
        return self.deploy(PYTHONPATH=str(self.tmp / "py"), FAKE_LOAD=str(self.tmp / "load"),
                           PI_DEPLOY_HEALTH_BUSY_WAIT="4", **env)

    def test_an_overloaded_pi_keeps_the_update_and_says_what_it_couldnt_check(self):
        new = self.commit("fine", compose="services: {web: {}}  # sick:timeouts\n")
        r = self.loaded(26)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(), new)
        self.assertEqual(self.state_file("pi-deploy-applied"), new)
        self.assertEqual(self.state_file("pi-deploy-rejected"), "")
        self.assertEqual(self.state_file("pi-deploy-good"), "")   # not known to be good
        done = json.loads((self.pi / "scripts" / "gsbot" / "deploy_state.json").read_text())["done"]
        self.assertIn("⚠️ couldn't check web: the Pi was too busy (load 26 on 4 cores) and the health checks "
                      "timed out. The update stays; look again once the Pi is calm", done)
        self.assertNotIn("health check passed", r.stdout)
        self.assertNotIn("rolled back", self.telegram())

    def test_an_overloaded_pi_still_rolls_back_a_real_failure(self):
        for marks in ("# sick:timeouts # broken", "# sick:badcheck", "# sick:loops"):
            with self.subTest(marks=marks):
                self.commit(marks, compose=f"services: {{web: {{}}}}  {marks}\n")
                r = self.loaded(26)
                self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
                self.assertEqual(self.head(), self.good)

    def test_timeouts_on_a_calm_pi_roll_back(self):
        self.commit("hangs", compose="services: {web: {}}  # sick:timeouts\n")
        r = self.loaded(2)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertEqual(self.head(), self.good)
        self.assertIn("web: unhealthy", self.telegram())

    def test_once_the_pi_is_calm_the_container_decides(self):
        new = self.commit("fine", compose="services: {web: {}}  # sick:timeouts # calm:healthy\n")
        r = self.loaded(26, 26, 26, 26, 2)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("health check passed", r.stdout)
        self.assertEqual(self.state_file("pi-deploy-good"), new)
        self.commit("hangs", compose="services: {web: {}}  # sick:timeouts\n")
        r = self.loaded(26, 26, 26, 26, 2)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertEqual(self.head(), new)

    def test_a_rollback_that_cant_be_checked_is_not_called_healthy(self):
        self.runs("services: {web: {}}  # sick:timeouts\n", "web")
        self.commit("break web", compose="services: {web: {}}  # broken\n")
        r = self.loaded(26)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        tg = self.telegram()
        self.assertIn(f"Couldn't tell if {self.good[:7]} is healthy: the Pi is too busy", tg)
        self.assertNotIn("Back to healthy", tg)
        self.assertNotIn("Still not healthy", tg)
        self.assertEqual(self.state_file("pi-deploy-good"), "")

    def status_page(self, code):
        f = self.work / "monitoring" / "status" / "server.py"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(code)
        return self.commit("status page")

    def test_a_status_page_that_dies_on_its_new_code_rolls_back(self):
        good = self.status_page("x = 1\n")
        self.deploy()
        st = json.loads(self.state.read_text())
        self.state.write_text(json.dumps({**st, "status-page": {"status": "running", "id": "s0"}}))
        self.status_page("x = 2  # broken\n")
        r = self.deploy()
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertEqual(self.head(), good)
        st = json.loads(self.state.read_text())
        self.assertEqual(st["log"], ["restart status-page"] * 2)      # the new code, then the old one again
        self.assertEqual(st["status-page"]["status"], "running")
        self.assertIn("Back to healthy", self.telegram())

    def test_rollback_starts_only_what_ran_before(self):
        self.commit("break web", compose="services: {web: {}}  # broken\n")
        r = self.deploy()
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertEqual(json.loads(self.state.read_text())["ups"][-1], ["web"])   # not "extra"

    def test_orphans_are_removed_also_where_pihole_runs(self):
        # 2026-12-20: --remove-orphans was added only to the plain `up`, which the Pi (it runs
        # Pi-hole) swaps for a `up --no-deps <services>` without it
        for i, services in enumerate(("web\nextra", "web\npihole\nextra")):
            with self.subTest(services=services):
                self.commit(f"change {i}", compose=f"services: {{web: {{image: o{i}}}}}\n")
                r = self.deploy(FAKE_SERVICES=services)
                if "pihole" in services:   # the fake can't render pihole: it's retried, the rest applied
                    self.assertIn("Everything else is applied", r.stdout + r.stderr)
                else:
                    self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                args = json.loads(self.state.read_text())["up_args"][-1]
                self.assertIn("--remove-orphans", args)
                if "pihole" in services:
                    self.assertIn("--no-deps", args)
                    self.assertNotIn("pihole", args)   # never recreated as a side effect

    LISTED = "services:\n  web: {}\n  db: {}\n  old: {}\n"
    WITHOUT_OLD = "services:\n  web: {}\n  db: {}\n"

    def runs(self, compose, *names):
        """The Pi is on a commit with this compose file, and these containers run."""
        self.good = self.commit("before", compose=compose)
        self.git("-C", str(self.pi), "pull", "-q", "--ff-only")
        self.state.write_text(json.dumps({n: {"status": "running", "id": f"{n}0"} for n in names}))

    def containers(self):
        return {k: v["status"] for k, v in json.loads(self.state.read_text()).items() if isinstance(v, dict)}

    def test_a_removed_service_is_no_reason_to_roll_back(self):
        self.runs(self.LISTED, "web", "db", "old")
        new = self.commit("remove old", compose=self.WITHOUT_OLD)
        r = self.deploy()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(), new)
        self.assertEqual(self.containers(), {"web": "running", "db": "running"})
        self.assertIn("health check passed", r.stdout)

    def test_a_removed_service_when_the_same_update_brings_the_code_for_it(self):
        # the merge that removes a service also brings this logic: the old script pulls it and hands over
        script = self.work / "scripts" / "pi-deploy.sh"
        new_script = script.read_text()
        script.write_text(new_script.replace("removed_services() {", "removed_services() { return 0\n", 1))
        self.assertNotEqual(script.read_text(), new_script)
        self.runs(self.LISTED, "web", "db", "old")
        script.write_text(new_script)
        new = self.commit("remove old", compose=self.WITHOUT_OLD)
        r = self.deploy()
        self.assertIn("carrying on with the new copy", r.stdout)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(), new)

    def test_a_vanished_container_still_in_compose_rolls_back(self):
        self.runs(self.LISTED, "web", "db", "old")
        self.commit("lose db, remove old", compose=self.WITHOUT_OLD + "# vanish db\n")
        r = self.deploy()
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertEqual(self.head(), self.good)
        self.assertIn("db: gone", self.telegram())
        self.assertNotIn("old: gone", self.telegram())

    def test_a_removed_service_next_to_a_broken_one_rolls_back_both(self):
        self.runs(self.LISTED, "web", "db", "old")
        self.commit("remove old, break web", compose=self.WITHOUT_OLD + "# broken\n")
        r = self.deploy()
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertEqual(self.head(), self.good)
        self.assertIn("web: exited", self.telegram())
        self.assertNotIn("old: gone", self.telegram())
        self.assertEqual(self.containers(), {"web": "running", "db": "running", "old": "running"})
        self.assertIn("Back to healthy", self.telegram())

    def test_a_service_list_that_cant_be_read_excuses_nothing(self):
        for before, after in ((self.LISTED + "# nolist\n", self.WITHOUT_OLD),
                              (self.LISTED, self.WITHOUT_OLD + "# nolist\n")):
            with self.subTest(unreadable="old" if "nolist" in before else "new"):
                self.runs(before, "web", "db", "old")
                self.commit("remove old", compose=after)
                r = self.deploy()
                self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
                self.assertIn("old: gone", self.telegram())
                (self.tmp / "tg").unlink()

    def test_a_machine_left_without_services_deploys_and_drops_the_removed_one(self):
        self.runs("services:\n  web: {}  # off\n  old: {}\n", "old")
        new = self.commit("remove old", compose="services:\n  web: {}  # off\n")
        r = self.deploy()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(), new)
        self.assertEqual(self.containers(), {})

    def test_a_machine_with_only_pihole_drops_the_removed_service(self):
        self.runs("services:\n  pihole: {}\n  old: {}\n", "pihole", "old")
        self.commit("remove old", compose="services:\n  pihole: {}\n")
        r = self.deploy()   # the fake can't render pihole: it's retried, the rest applied
        self.assertIn("Everything else is applied", r.stdout + r.stderr)
        self.assertEqual(self.containers(), {"pihole": "running"})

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

    def test_new_monitoring_files_stay_readable_under_a_strict_umask(self):
        # the auto-update service runs with UMask=0077; docker-stats reads its script as nobody
        (self.work / "monitoring" / "docker-stats").mkdir(parents=True)
        (self.work / "monitoring" / "docker-stats" / "exporter.py").write_text("print('hi')\n")
        self.commit("add monitoring")
        r = subprocess.run(["bash", "-c", 'umask 077; exec bash "$0"', str(self.pi / "scripts" / "pi-deploy.sh")],
                           cwd=self.pi, env={**self.env, "PI_REPO_DIR": str(self.pi)},
                           capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        f = self.pi / "monitoring" / "docker-stats" / "exporter.py"
        self.assertEqual(f.stat().st_mode & 0o777, 0o644)
        self.assertEqual(f.parent.stat().st_mode & 0o777, 0o755)

    def test_monitoring_files_stay_readable_after_a_rollback_under_a_strict_umask(self):
        f = self.work / "monitoring" / "docker-stats" / "exporter.py"
        f.parent.mkdir(parents=True)
        f.write_text("x = 1\n")
        self.runs("services: {web: {}}\n", "web")
        for broken in ({"compose": "services: {web: {}}  # broken\n"},      # health check rollback
                       {"compose": "services: {web: {}}\n", "bot": "def broken(:\n"}):   # doesn't compile
            with self.subTest(broken=broken):
                f.write_text(f"x = 2  # {sorted(broken)}\n")
                self.commit("break", **broken)
                r = subprocess.run(["bash", "-c", 'umask 077; exec bash "$0"', str(self.pi / "scripts" / "pi-deploy.sh")],
                                   cwd=self.pi, env={**self.env, "PI_REPO_DIR": str(self.pi)},
                                   capture_output=True, text=True, timeout=120)
                self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertEqual(self.head(), self.good)
                live = self.pi / "monitoring" / "docker-stats" / "exporter.py"
                self.assertEqual(live.read_text(), "x = 1\n")
                self.assertEqual(live.stat().st_mode & 0o777, 0o644)
                self.assertEqual(live.parent.stat().st_mode & 0o777, 0o755)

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

    def test_a_stalled_compose_up_ends_in_the_rollback(self):
        self.commit("break web, compose hangs", compose="services: {web: {}}  # broken\n")
        r = self.deploy(FAKE_STALL="new", PI_DEPLOY_UP_SECONDS="5")
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertEqual(self.head(), self.good)
        self.assertIn("took longer than 5s", self.telegram())
        self.assertIn("Back to healthy", self.telegram())

    def test_a_rollback_cut_off_midway_is_finished_by_the_next_run(self):
        bad = self.commit("break web", compose="services: {web: {}}  # broken\n")
        # the rollback's own `up` hangs: the power goes there, after the git reset
        p = subprocess.Popen(["bash", str(self.pi / "scripts" / "pi-deploy.sh")], cwd=self.pi, start_new_session=True,
                             env={**self.env, "PI_REPO_DIR": str(self.pi), "FAKE_STALL": "old"},
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        stalled = Path(str(self.state) + ".stalled")
        end = time.time() + 60
        while not stalled.exists() and p.poll() is None and time.time() < end:
            time.sleep(0.05)
        subprocess.run(["pkill", "-KILL", "-s", str(p.pid)])
        p.wait(10)
        self.assertTrue(stalled.exists())
        self.assertEqual(self.head(), self.good)
        r = self.deploy()
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertEqual(self.head(), self.good)
        self.assertEqual(json.loads(self.state.read_text())["log"][-1], "up ok")
        self.assertEqual(self.state_file("pi-deploy-rejected"), bad)
        self.assertIn("Back to healthy", self.telegram())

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
