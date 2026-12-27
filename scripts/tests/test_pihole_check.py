"""Tests for scripts/pihole_check.py and the Pi-hole check (step 6c) in scripts/pi-deploy.sh.

Run: python3 -m unittest discover -s scripts/tests -v
The check script is tested on its own (pure parts, then against a fake docker and a small DNS
server on a loopback TCP port, since the Pi runner may only use TCP 47800-47899 on 127.0.0.1).
The deploy step runs the real pi-deploy.sh with a stand-in pihole_check.py, as in
test_deploy_health.py. A last test uses a real Pi-hole container when Docker and the image are here.
"""
from __future__ import annotations

import json
import os
import shutil
import socketserver
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parent
CHECK = SCRIPTS / "pihole_check.py"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(HERE))

import pihole_check as pc  # noqa: E402
import test_deploy_health as tdh  # noqa: E402  (its fakes; module import, so its tests aren't run twice)
from ci_ports import local_server  # noqa: E402

LIST_A = "https://example.org/a.txt"
LIST_B = "https://example.org/b.txt"


def snap(**kw) -> dict:
    """A healthy sample, with some fields replaced."""
    st = {"running": True, "mode": "NULL", "blocking_active": True, "blocked_name": "doubleclick.net",
          "gravity_error": "", "answers": {"local": True, "lan": True},
          "outside": {"local": True, "lan": True}, "blocks": {"local": True, "lan": True},
          "upstream": None, "lists": {LIST_A: "loaded"}, "list_names": {LIST_A: "List A"}}
    st.update(kw)
    return st


class Evaluate(unittest.TestCase):
    def test_healthy_is_all_ok(self):
        problems, warnings, oks = pc.evaluate(snap(), snap())
        self.assertEqual((problems, warnings), ([], []))
        self.assertIn("blocks ads (doubleclick.net)", oks)
        self.assertIn("1 repo blocklist(s) loaded", oks)

    def test_blocking_that_worked_and_stopped_is_a_problem(self):
        problems, _, _ = pc.evaluate(snap(), snap(blocks={"local": False, "lan": True}))
        self.assertEqual(len(problems), 1)
        self.assertIn("doesn't block an ad domain (doubleclick.net) through 127.0.0.1", problems[0])

    def test_without_a_before_nothing_is_a_problem(self):
        problems, warnings, _ = pc.evaluate(None, snap(blocks={"local": False, "lan": False}))
        self.assertEqual(problems, [])
        self.assertEqual(len(warnings), 1)

    def test_not_running_is_a_problem_only_when_it_ran_before(self):
        self.assertEqual(pc.evaluate(snap(), {"running": False})[0],
                         ["Pi-hole isn't running (it was before the update)"])
        self.assertEqual(pc.evaluate({"running": False}, {"running": False}), ([], [], []))
        self.assertEqual(pc.evaluate(None, {"running": False}), ([], [], []))

    def test_dns_that_stops_answering_is_a_problem(self):
        problems, _, _ = pc.evaluate(snap(), snap(answers={"local": True, "lan": False}))
        self.assertEqual(problems, ["Pi-hole doesn't answer DNS through the LAN address"])

    def test_a_list_that_never_loaded_is_a_warning_with_the_fix(self):
        before = snap(lists={LIST_A: "loaded", LIST_B: "missing"}, list_names={LIST_A: "A", LIST_B: "B"})
        problems, warnings, _ = pc.evaluate(before, dict(before))
        self.assertEqual(problems, [])
        self.assertEqual(len(warnings), 1)
        self.assertIn("blocklist B isn't in gravity.db", warnings[0])
        self.assertIn("scripts/pihole-adlists.sh", warnings[0])

    def test_a_list_that_was_loaded_and_is_gone_is_a_problem(self):
        problems, _, _ = pc.evaluate(snap(), snap(lists={LIST_A: "failed"}))
        self.assertEqual(len(problems), 1)
        self.assertIn("didn't download and has no older copy", problems[0])

    def test_a_list_switched_off_by_hand_is_left_alone(self):
        problems, warnings, oks = pc.evaluate(snap(), snap(lists={LIST_A: "off"}))
        self.assertEqual((problems, warnings), ([], []))
        self.assertIn("List A: switched off on the Pi, left alone", oks)

    def test_empty_gravity_after_the_update_is_a_problem(self):
        problems, _, _ = pc.evaluate(snap(), snap(blocked_name=None, blocks={}))
        self.assertEqual(problems, ["Pi-hole's gravity holds no domains, so nothing gets blocked"])

    def test_blocking_switched_off_is_only_a_warning(self):
        # the bot's /dns pause does this on purpose: an alert, never a rollback
        problems, warnings, _ = pc.evaluate(snap(), snap(blocking_active=False, blocks={"local": False}))
        self.assertEqual(problems, [])
        self.assertIn("switched off", warnings[0])

    def test_unreadable_gravity_is_a_warning(self):
        problems, warnings, _ = pc.evaluate(snap(), snap(blocked_name=None, gravity_error="locked"))
        self.assertEqual(problems, [])
        self.assertIn("locked", warnings[0])

    def test_outside_lookup_failing_with_the_internet_down_is_a_warning(self):
        now = snap(outside={"local": False, "lan": False}, upstream=False)
        problems, warnings, _ = pc.evaluate(snap(), now)
        self.assertEqual(problems, [])
        self.assertIn("internet down", warnings[0])

    def test_outside_lookup_failing_with_the_internet_up_is_a_problem(self):
        for upstream in (True, None):
            now = snap(outside={"local": False, "lan": True}, upstream=upstream)
            problems, _, _ = pc.evaluate(snap(), now)
            self.assertEqual(problems, ["A normal site (cloudflare.com) doesn't resolve through Pi-hole on 127.0.0.1"])

    def test_a_lookup_where_dns_does_not_answer_is_reported_once(self):
        now = snap(answers={"local": False, "lan": True}, outside={"local": False, "lan": True},
                   blocks={"local": False, "lan": True})
        problems, _, _ = pc.evaluate(snap(), now)
        self.assertEqual(problems, ["Pi-hole doesn't answer DNS through 127.0.0.1"])


class Pieces(unittest.TestCase):
    def test_is_blocked_per_mode(self):
        r = lambda rcode, *addrs: {"ok": True, "rcode": rcode, "addrs": list(addrs)}  # noqa: E731
        self.assertTrue(pc.is_blocked(r("NOERROR", "0.0.0.0"), "NULL"))
        self.assertFalse(pc.is_blocked(r("NOERROR", "142.250.1.1"), "NULL"))
        self.assertFalse(pc.is_blocked(r("NXDOMAIN"), "NULL"))
        self.assertTrue(pc.is_blocked(r("NXDOMAIN"), "NXDOMAIN"))
        self.assertTrue(pc.is_blocked(r("NOERROR"), "NODATA"))
        self.assertTrue(pc.is_blocked(r("NOERROR", "192.168.1.2"), "IP"))
        self.assertFalse(pc.is_blocked(r("NOERROR", "142.250.1.1"), "IP"))
        self.assertFalse(pc.is_blocked({"ok": False, "rcode": "", "addrs": []}, "NULL"))

    def test_upstream_servers_skip_the_containers_own_loopback(self):
        self.assertEqual(pc.upstream_servers("[ 1.1.1.1, 9.9.9.9#5353, 127.0.0.1#5335, ::1 ]"),
                         [("1.1.1.1", 53), ("9.9.9.9", 5353)])

    def test_repo_lists_read_like_the_adlists_script(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "adlists.txt"
            f.write_text(f"# comment\n\n{LIST_A}\tList A note\n{LIST_B}\nnot-a-url\n")
            self.assertEqual(pc.repo_lists(f), [(LIST_A, "List A note"), (LIST_B, "")])
            self.assertEqual(pc.repo_lists(Path(d) / "none"), [])

    def test_list_state(self):
        self.assertEqual(pc.list_state(None), "missing")
        self.assertEqual(pc.list_state({"enabled": 0, "status": 4, "number": 0}), "off")
        self.assertEqual(pc.list_state({"enabled": 1, "status": 4, "number": 0}), "failed")
        self.assertEqual(pc.list_state({"enabled": 1, "status": 3, "number": 10}), "loaded")
        self.assertEqual(pc.list_state({"enabled": 1, "status": 2, "number": 0}), "empty")

    def test_watch_waits_for_dns_but_not_for_a_list(self):
        t = [0.0]
        clock = lambda: t[0]  # noqa: E731

        def sleep(s):
            t[0] += s
        samples = iter([snap(answers={"local": False, "lan": True}), snap()])
        p, w, _ = pc.watch(snap(), lambda: next(samples), wait=30, interval=5, sleep=sleep, clock=clock)
        self.assertEqual((p, w, t[0]), ([], [], 5))
        calls = [0]

        def take():
            calls[0] += 1
            return snap(lists={LIST_A: "missing"})
        pc.watch(None, take, wait=30, interval=5, sleep=sleep, clock=clock)
        self.assertEqual(calls[0], 1)
        calls[0] = 0

        def internet_down():   # wrong before too (a warning): nothing to wait for
            calls[0] += 1
            return snap(outside={"local": False, "lan": False}, upstream=False)
        pc.watch(snap(), internet_down, wait=30, interval=5, sleep=sleep, clock=clock)
        self.assertEqual(calls[0], 1)


# ---------------------------------------------------------------- lookup speed (step 6d), pure parts

class Speed(unittest.TestCase):
    def test_no_usual_until_three_runs(self):
        self.assertEqual(pc.usual_speed([{"cached": 1.0, "new": 30.0}] * 2), {})
        usual = pc.usual_speed([{"cached": 1.0, "new": 30.0}, {"cached": 3.0, "new": 50.0},
                                {"cached": 2.0, "new": None}, {"cached": "x", "new": 40.0}])
        self.assertEqual(usual, {"cached": 2.0, "new": 40.0})   # junk and missing values are skipped

    def test_slow_needs_twice_the_usual_and_the_margin(self):
        usual = {"cached": 1.0, "new": 30.0}
        self.assertEqual(pc.slow_kinds(usual, {"cached": 9.0, "new": 100.0}), [])   # 9x but only +8 ms
        self.assertEqual(pc.slow_kinds(usual, {"cached": 12.0, "new": 106.0}), ["cached", "new"])
        usual = {"cached": 20.0, "new": 200.0}
        self.assertEqual(pc.slow_kinds(usual, {"cached": 39.0, "new": 399.0}), [])   # over the margin, under 2x
        self.assertEqual(pc.slow_kinds(usual, {"cached": None, "new": 401.0}), ["new"])
        self.assertEqual(pc.slow_kinds({}, {"cached": 500.0, "new": 5000.0}), [])   # no usual yet: no verdict

    def test_median_needs_more_than_half_answered(self):
        self.assertEqual(pc.median_ms([1.0, 2.0, None, 9.0, None], 5), 2.0)
        self.assertIsNone(pc.median_ms([1.0, None, None, None], 4))

    def test_fresh_names_are_new_every_time(self):
        a, b = pc.fresh_name("cloudflare.com"), pc.fresh_name("cloudflare.com")
        self.assertNotEqual(a, b)
        self.assertTrue(a.endswith(".cloudflare.com") and pc.NAME_RE.match(a))

    def test_lines_say_whether_the_upstream_is_slow_too(self):
        usual = {"cached": 1.0, "new": 30.0, "upstream": 25.0}
        lines = pc.speed_lines({"cached": 1.0, "new": 300.0, "upstream": 280.0}, usual, ["new"], 5)
        self.assertIn("SUMMARY: cached 1.0 ms, new 300 ms (usual 1.0 ms / 30 ms)", lines)
        self.assertIn("SLOW: new lookups take 300 ms, usually 30 ms", lines)
        self.assertTrue(any(x.startswith("NOTE: the upstream DNS is slow from the Pi itself") for x in lines))
        lines = pc.speed_lines({"cached": 1.0, "new": 300.0, "upstream": 26.0}, usual, ["new"], 5)
        self.assertTrue(any("so the delay is in Pi-hole" in x for x in lines))
        lines = pc.speed_lines({"cached": 1.0, "new": 30.0, "upstream": None}, {}, [], 1)
        self.assertIn("SUMMARY: cached 1.0 ms, new 30 ms (learning the usual speed: 1 of 3 runs)", lines)
        self.assertFalse(any("upstream" in x for x in lines))

    def test_a_slow_moment_that_passes_on_the_recheck_is_not_a_slowdown(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        hist = tmp / "speed.json"
        hist.write_text(json.dumps([{"ts": 1, "cached": 1.0, "new": 30.0}] * 4))
        ph = mock.Mock()
        ph.running.return_value = True
        ph.config.return_value = "[ 127.0.0.1#5335 ]"
        slept = []
        takes = iter([{"cached": 1.0, "new": 400.0}, {"cached": 1.1, "new": 32.0}])
        with mock.patch.object(pc, "measure", side_effect=lambda *a, **k: next(takes)), \
                mock.patch("sys.stdout"):
            rc = pc.speed(ph, hist, recheck=20, sleep=slept.append)
        self.assertEqual((rc, slept), (0, [20]))
        last = json.loads(hist.read_text())[-1]
        self.assertEqual((last["cached"], last["new"]), (1.0, 32.0))   # the better of the two

    def test_history_keeps_the_last_ten_and_survives_junk(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        hist = tmp / "speed.json"
        hist.write_text("not json")
        self.assertEqual(pc.load_history(hist), [])
        pc.save_history(hist, [{"ts": i, "cached": 1.0, "new": 30.0} for i in range(15)])
        self.assertEqual([h["ts"] for h in pc.load_history(hist)], list(range(5, 15)))


# ---------------------------------------------------------------- against fake docker + DNS

FAKE_DOCKER = r'''#!/usr/bin/env python3
"""Fake docker for pihole_check.py: Pi-hole as described in $FAKE_PH (JSON)."""
import json, os, re, sys
ph = json.load(open(os.environ["FAKE_PH"]))
a = sys.argv[1:]
if a[:2] == ["inspect", "-f"]:
    if not ph.get("exists", True):
        print("Error: No such object: " + a[-1], file=sys.stderr); sys.exit(1)
    print("true" if ph.get("running", True) else "false"); sys.exit(0)
if a[:1] == ["exec"] and "--config" in a:
    print(ph["config"].get(a[-1], "")); sys.exit(0)
if a[:1] == ["exec"] and "sqlite3" in a:
    if "-readonly" not in a:
        print("writable!", file=sys.stderr); sys.exit(1)
    q = a[-1]
    if ph.get("db_error"):
        print("Error: database is locked", file=sys.stderr); sys.exit(1)
    if q.startswith("SELECT address"):
        rows = ph.get("adlists", [])
    elif q.startswith("SELECT domain FROM domainlist"):
        rows = [{"domain": d} for d in ph.get("allow", []) if "'" + d + "'" in q]
    elif "LIMIT" not in q:   # the known ad domains, named in the query
        rows = [{"d": d} for d in ph.get("gravity", []) if "'" + d + "'" in q]
    else:   # any gravity domain, the allowlist left out
        limit = int(re.search(r"LIMIT (\d+)", q).group(1))
        allow = set(ph.get("allow", []))
        rows = [{"d": d} for d in ph.get("gravity", []) if d.strip("|^") not in allow][:limit]
    if rows: print(json.dumps(rows))
    sys.exit(0)
sys.exit(1)
'''


def dns_reply(query: bytes, answers: dict) -> bytes:
    qid = query[:2]
    off, labels = 12, []
    while query[off]:
        n = query[off]
        labels.append(query[off + 1:off + 1 + n].decode())
        off += n + 1
    question = query[12:off + 5]
    ip = answers.get(".".join(labels))
    if ip is None:
        return qid + struct.pack(">HHHHH", 0x8183, 1, 0, 0, 0) + question
    rr = b"\xc0\x0c" + struct.pack(">HHIH", 1, 1, 60, 4) + bytes(int(x) for x in ip.split("."))
    return qid + struct.pack(">HHHHH", 0x8180, 1, 1, 0, 0) + question + rr


class DnsHandler(socketserver.BaseRequestHandler):
    def handle(self):
        data = self.request.recv(2)
        if len(data) < 2:
            return
        q = self.request.recv(struct.unpack(">H", data)[0])
        if b"phspeed-" in q:   # a made-up name: the upstream's round trip
            time.sleep(getattr(self.server, "new_delay", 0))
        r = dns_reply(q, self.server.answers)
        self.request.sendall(struct.pack(">H", len(r)) + r)


class AgainstFakes(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        socketserver.TCPServer.allow_reuse_address = True
        self.srv = local_server(socketserver.ThreadingTCPServer, DnsHandler)
        self.srv.daemon_threads = True
        self.srv.answers = {"pi.hole": "192.168.1.2", "cloudflare.com": "104.16.1.1",
                            "doubleclick.net": "0.0.0.0"}
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        bin_ = self.tmp / "bin"
        bin_.mkdir()
        (bin_ / "docker").write_text(FAKE_DOCKER)
        (bin_ / "docker").chmod(0o755)
        self.lists = self.tmp / "adlists.txt"
        self.lists.write_text(f"{LIST_A} List A\n")
        self.ph = {"config": {"dns.blocking.mode": "NULL", "dns.blocking.active": "true",
                              "dns.upstreams": "[ 127.0.0.1#9 ]"},
                   "gravity": ["||doubleclick.net^", "ads.example.com"], "allow": [],
                   "adlists": [{"address": LIST_A, "enabled": 1, "status": 2, "number": 900}]}
        self.env = {**os.environ, "PATH": f"{bin_}:{os.environ['PATH']}", "FAKE_PH": str(self.tmp / "ph.json"),
                    "PIHOLE_CHECK_PORT": str(self.srv.server_address[1]), "PIHOLE_CHECK_TCP": "1"}

    def run_check(self, *args):
        (self.tmp / "ph.json").write_text(json.dumps(self.ph))
        lists = [] if args[0] == "speed" else ["--lists", str(self.lists)]
        return subprocess.run([sys.executable, str(CHECK), *args, *lists], env=self.env,
                              capture_output=True, text=True, timeout=60)

    def snapshot(self):
        r = self.run_check("snapshot")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        path = self.tmp / "before.json"
        path.write_text(r.stdout)
        return path

    def test_snapshot_of_a_healthy_pihole(self):
        st = json.loads(self.snapshot().read_text())
        self.assertEqual(st["blocked_name"], "doubleclick.net")   # the adblock "||d^" form counts
        self.assertEqual((st["answers"], st["outside"], st["blocks"]),
                         ({"local": True}, {"local": True}, {"local": True}))
        self.assertEqual(st["lists"], {LIST_A: "loaded"})

    def test_check_passes_and_blocks_says_blocked(self):
        before = self.snapshot()
        r = self.run_check("check", "--before", str(before), "--wait", "0")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("OK: blocks ads (doubleclick.net)", r.stdout)
        self.assertIn("Pi-hole check passed", r.stdout)
        r = self.run_check("blocks")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "blocked: doubleclick.net"))

    def test_an_ad_domain_that_now_resolves_fails_the_check(self):
        before = self.snapshot()
        self.srv.answers["doubleclick.net"] = "142.250.1.1"
        r = self.run_check("check", "--before", str(before), "--wait", "0")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("PROBLEM: Pi-hole doesn't block an ad domain (doubleclick.net) through 127.0.0.1", r.stdout)
        r = self.run_check("blocks")
        self.assertEqual(r.returncode, 1, r.stdout)

    def test_an_allowlisted_domain_is_not_used_as_the_ad_domain(self):
        self.ph["allow"] = ["doubleclick.net"]
        self.srv.answers["doubleclick.net"] = "142.250.1.1"
        self.srv.answers["ads.example.com"] = "0.0.0.0"
        st = json.loads(self.snapshot().read_text())
        self.assertEqual((st["blocked_name"], st["blocks"]), ("ads.example.com", {"local": True}))

    def test_repo_list_never_loaded_is_a_warning(self):
        self.lists.write_text(f"{LIST_A}\n{LIST_B} HaGeZi\n")
        before = self.snapshot()
        r = self.run_check("check", "--before", str(before), "--wait", "0")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("WARNING: Pi-hole blocklist HaGeZi isn't in gravity.db", r.stdout)
        self.assertIn("(with warnings)", r.stdout)

    def test_pihole_stopped_after_the_update(self):
        before = self.snapshot()
        self.ph["running"] = False
        r = self.run_check("check", "--before", str(before), "--wait", "0")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("PROBLEM: Pi-hole isn't running", r.stdout)

    def test_no_pihole_on_this_machine_is_nothing_to_check(self):
        self.ph["exists"] = False
        r = self.run_check("check", "--wait", "0")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("isn't running here", r.stdout)

    def test_unreadable_gravity_never_fails_blocks(self):
        self.ph["db_error"] = True
        r = self.run_check("blocks")
        self.assertEqual(r.returncode, 2, r.stdout)

    def test_speed_learns_then_flags_slow_new_lookups(self):
        hist = self.tmp / "speed.json"
        for i in range(3):
            r = self.run_check("speed", "--history", str(hist), "--recheck", "0")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("SPEED: cached lookup", r.stdout)
        self.assertIn("(learning the usual speed: 2 of 3 runs)", r.stdout)
        self.assertEqual(len(json.loads(hist.read_text())), 3)
        r = self.run_check("speed", "--history", str(hist), "--recheck", "0")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertRegex(r.stdout, r"SUMMARY: cached \S+ ms, new \S+ ms \(usual ")
        self.srv.new_delay = 0.3
        r = self.run_check("speed", "--history", str(hist), "--recheck", "0")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertRegex(r.stdout, r"SLOW: new lookups take \d+ ms, usually ")
        self.assertNotIn("SLOW: cached", r.stdout)
        self.assertEqual(len(json.loads(hist.read_text())), 5)

    def test_speed_without_pihole_or_answers(self):
        hist = self.tmp / "speed.json"
        self.ph["exists"] = False
        r = self.run_check("speed", "--history", str(hist))
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "Pi-hole isn't running here, nothing to time"))
        self.ph["exists"] = True
        self.srv.shutdown()
        self.srv.server_close()
        r = self.run_check("speed", "--history", str(hist))
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertFalse(hist.exists())   # a run with no answers isn't kept as the usual

    def test_dns_that_comes_back_within_the_wait_passes(self):
        before = self.snapshot()
        port = self.srv.server_address[1]
        self.srv.shutdown()
        self.srv.server_close()

        def back():   # the same port again after a few seconds, like a restarted Pi-hole
            time.sleep(2)
            self.srv = socketserver.ThreadingTCPServer(("127.0.0.1", port), DnsHandler)
            self.srv.daemon_threads = True
            self.srv.answers = {"pi.hole": "192.168.1.2", "cloudflare.com": "104.16.1.1",
                                "doubleclick.net": "0.0.0.0"}
            self.srv.serve_forever()
        threading.Thread(target=back, daemon=True).start()
        self.addCleanup(lambda: (self.srv.shutdown(), self.srv.server_close()))
        r = self.run_check("check", "--before", str(before), "--wait", "20", "--interval", "1")
        self.assertEqual(r.returncode, 0, r.stdout)


# ---------------------------------------------------------------- pi-deploy.sh step 6c

# pihole_check.py stand-in: `snapshot` records the commit the Pi is on; each `check` answers with the
# next [exit code, output] of $FAKE_PH_PLAN (the last one repeats); `blocks` says blocked.
FAKE_CHECK = r'''#!/usr/bin/env python3
import json, os, subprocess, sys
log = open(os.environ["FAKE_LOG"], "a")
cmd = sys.argv[1]
if cmd == "snapshot":
    head = subprocess.run(["git", "-C", os.environ["FAKE_DIR"], "rev-parse", "HEAD"], capture_output=True,
                          text=True).stdout.strip()
    log.write(f"ph snapshot {head}\n"); print(json.dumps({"running": True})); sys.exit(0)
if cmd == "blocks":
    print("blocked: doubleclick.net"); sys.exit(0)
if cmd == "speed":   # has the timing (pi-deploy.sh looks for: def slow_kinds)
    log.write("speed " + " ".join(sys.argv[2:]) + "\n")
    rc, out = json.loads(os.environ.get("FAKE_SPEED", '[0, "SUMMARY: cached 1.0 ms, new 30 ms"]'))
    print(out); sys.exit(rc)
log.write("ph " + " ".join(sys.argv[1:]) + "\n")
plan = json.loads(os.environ.get("FAKE_PH_PLAN", '[[0, "OK: blocks ads (doubleclick.net)"]]'))
n_path = os.environ["FAKE_LOG"] + ".n"
n = int(open(n_path).read()) if os.path.exists(n_path) else 0
open(n_path, "w").write(str(n + 1))
rc, out = plan[min(n, len(plan) - 1)]
print(out); sys.exit(rc)
'''
PROBLEM = [1, "OK: answers DNS\nPROBLEM: Pi-hole doesn't block an ad domain (doubleclick.net) through 127.0.0.1"]
WARNING = [0, "OK: answers DNS\nWARNING: Pi-hole blocklist HaGeZi isn't in gravity.db (fix ...)"]
OK = [0, "OK: answers DNS\nOK: blocks ads (doubleclick.net)\nPi-hole check passed"]


@unittest.skipUnless(shutil.which("git") and shutil.which("bash"), "needs git and bash")
class DeployStep(unittest.TestCase):
    setUp_base = tdh.PiDeployRollback.setUp
    git = tdh.PiDeployRollback.git
    deploy = tdh.PiDeployRollback.deploy
    head = tdh.PiDeployRollback.head
    state_file = tdh.PiDeployRollback.state_file
    telegram = tdh.PiDeployRollback.telegram

    def setUp(self):
        self.setUp_base()
        # the Pi gets the check script with the next commit (so the base's "first" stays as it is)
        (self.work / "scripts" / "pihole_check.py").write_text(FAKE_CHECK)
        (self.work / "config" / "pihole").mkdir(parents=True)
        (self.work / "config" / "pihole" / "adlists.txt").write_text(f"{LIST_A}\n")
        self.commit("add the check")
        r = self.deploy(FAKE_PH_PLAN=json.dumps([OK]))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.good = self.head()
        for f in (self.tmp / "log", self.tmp / "log.n", self.tmp / "tg"):
            f.unlink(missing_ok=True)

    def commit(self, msg, compose=None, bot=None):
        return tdh.PiDeployRollback.commit(self, msg, compose=compose, bot=bot)

    def docs(self, text="x"):
        (self.work / "notes.md").write_text(text)
        return self.commit("docs " + text)

    def calls(self):
        p = self.tmp / "log"
        return [x for x in p.read_text().splitlines() if x.startswith("ph ")] if p.exists() else []

    def test_healthy_update_passes_and_compares_with_before(self):
        new = self.commit("fine", compose="services: {web: {image: x}}\n")
        r = self.deploy(FAKE_PH_PLAN=json.dumps([OK]))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(), new)
        self.assertIn("Pi-hole check:", r.stdout)
        calls = self.calls()
        self.assertEqual(calls[0], f"ph snapshot {self.good}")   # taken before the pull
        self.assertRegex(calls[1], r"^ph check --lan \S* --wait 60 --lists .*/config/pihole/adlists\.txt"
                                   r" --before .*pi-deploy-before-[0-9a-f]+\.pihole\.json$")
        self.assertEqual(self.state_file("pi-deploy-good"), new)
        self.assertEqual(list((self.tmp / "state").glob("pi-deploy-before-*")), [])
        self.assertEqual(self.telegram(), "")

    def test_pihole_broken_by_a_container_update_rolls_back(self):
        bad = self.commit("break pihole", compose="services: {web: {image: y}}\n")
        r = self.deploy(FAKE_PH_PLAN=json.dumps([PROBLEM, OK]))
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertEqual(self.head(), self.good)
        self.assertEqual(self.state_file("pi-deploy-rejected"), bad)
        self.assertEqual(self.state_file("pi-deploy-applied"), self.good)
        tg = self.telegram()
        self.assertIn(f"rolled back to {self.good[:7]}", tg)
        self.assertIn("• Pi-hole doesn't block an ad domain (doubleclick.net)", tg)
        self.assertIn("Pi-hole answers and blocks ads again", tg)
        self.assertEqual(len(self.calls()), 3)   # snapshot, the check, the check after going back
        self.assertRegex(self.calls()[2], r"--before \S+\.before$")   # the snapshot survives the cleanup

    def test_pihole_still_broken_after_going_back_says_so(self):
        self.commit("break pihole", compose="services: {web: {image: y}}\n")
        r = self.deploy(FAKE_PH_PLAN=json.dumps([PROBLEM]))
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("Pi-hole is still not right after going back", self.telegram())

    def test_pihole_broken_on_an_update_that_did_not_touch_it_only_alerts(self):
        new = self.docs()
        r = self.deploy(FAKE_PH_PLAN=json.dumps([PROBLEM]))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(), new)
        tg = self.telegram()
        self.assertIn("Pi-hole broke during the update", tg)
        self.assertIn("didn't touch the containers or Pi-hole, so it wasn't rolled back", tg)
        self.assertNotIn("rolled back to", tg)

    def test_report_mode_alerts_and_keeps_the_update(self):
        new = self.commit("break pihole", compose="services: {web: {image: y}}\n")
        r = self.deploy(FAKE_PH_PLAN=json.dumps([PROBLEM]), PI_DEPLOY_PIHOLE_CHECK="report")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(), new)
        self.assertIn("Report mode", self.telegram())
        self.assertNotEqual(self.state_file("pi-deploy-good"), new)   # not recorded as a good commit

    def test_a_warning_alerts_once_then_says_when_it_is_fixed(self):
        self.docs("1")
        r = self.deploy(FAKE_PH_PLAN=json.dumps([WARNING]))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        tg = self.telegram()
        self.assertEqual(tg.count("HaGeZi"), 1)
        self.assertIn("Nothing was rolled back", tg)
        self.docs("2")
        (self.tmp / "log.n").unlink()
        self.assertEqual(self.deploy(FAKE_PH_PLAN=json.dumps([WARNING])).returncode, 0)
        self.assertEqual(self.telegram(), tg)   # the same alert isn't sent again within 6 h
        self.docs("3")
        (self.tmp / "log.n").unlink()
        self.assertEqual(self.deploy(FAKE_PH_PLAN=json.dumps([OK])).returncode, 0)
        self.assertIn("Pi-hole is all right again", self.telegram())

    def test_a_check_that_cannot_run_changes_nothing(self):
        new = self.commit("fine", compose="services: {web: {image: z}}\n")
        r = self.deploy(FAKE_PH_PLAN=json.dumps([[2, "Pi-hole check couldn't run: docker: boom"]]))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(), new)
        self.assertEqual(self.telegram(), "")

    def test_off_skips_it(self):
        self.commit("fine", compose="services: {web: {image: z}}\n")
        r = self.deploy(FAKE_PH_PLAN=json.dumps([PROBLEM]), PI_DEPLOY_PIHOLE_CHECK="off")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.speed_calls(), [])   # the timing goes off with the check

    # ---- 6d: lookup speed
    def speed_calls(self):
        p = self.tmp / "log"
        return [x for x in p.read_text().splitlines() if x.startswith("speed ")] if p.exists() else []

    def done(self):
        return json.loads((self.pi / "scripts" / "gsbot" / "deploy_state.json").read_text())["done"]

    def test_every_deploy_times_lookups_and_reports_the_numbers(self):
        self.docs()
        r = self.deploy()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertRegex(self.speed_calls()[0], r"^speed --history .*/pi-deploy-pihole-speed\.json$")
        self.assertIn("Pi-hole lookups: cached 1.0 ms, new 30 ms", self.done())
        self.assertEqual(self.telegram(), "")

    def test_a_slowdown_alerts_once_never_rolls_back_then_says_when_it_is_fixed(self):
        slow = [1, "SUMMARY: cached 1.0 ms, new 400 ms (usual 1.0 ms / 30 ms)\n"
                   "SLOW: new lookups take 400 ms, usually 30 ms\n"
                   "NOTE: the upstream answers the Pi itself as fast as usual (25 ms), so the delay is in Pi-hole"]
        new = self.commit("slow", compose="services: {web: {image: s}}\n")
        r = self.deploy(FAKE_SPEED=json.dumps(slow))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(), new)                         # kept: a slowdown never rolls back
        self.assertEqual(self.state_file("pi-deploy-good"), new)
        tg = self.telegram()
        self.assertIn("Pi-hole lookups are slower than usual after the update", tg)
        self.assertIn("• new lookups take 400 ms, usually 30 ms", tg)
        self.assertIn("• the upstream answers the Pi itself", tg)
        self.assertIn("never undoes an update", tg)
        self.assertTrue(any(d.startswith("⚠️ Pi-hole lookups slower than usual") for d in self.done()))
        self.docs("2")
        self.assertEqual(self.deploy(FAKE_SPEED=json.dumps(slow)).returncode, 0)
        self.assertEqual(self.telegram(), tg)                      # not again within 6 h
        self.docs("3")
        self.assertEqual(self.deploy().returncode, 0)
        self.assertIn("Pi-hole lookups are back to their usual speed: cached 1.0 ms, new 30 ms", self.telegram())

    def test_timing_that_cannot_run_or_is_switched_off_changes_nothing(self):
        new = self.docs()
        r = self.deploy(FAKE_SPEED=json.dumps([2, "Pi-hole lookup timing couldn't run: boom"]))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((self.head(), self.telegram()), (new, ""))
        self.assertIn("⚠️ Pi-hole lookup timing couldn't run: boom", self.done())
        self.docs("2")
        r = self.deploy(PI_DEPLOY_PIHOLE_SPEED="off")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(len(self.speed_calls()), 1)


# ---------------------------------------------------------------- a real Pi-hole, when Docker is here

IMAGE = "pihole/pihole:2026.11.0"


def _docker_ready() -> bool:
    if not shutil.which("docker"):
        return False
    r = subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True)
    return r.returncode == 0


@unittest.skipUnless(_docker_ready(), f"needs docker and {IMAGE}")
class RealPihole(unittest.TestCase):
    """The queries against a real Pi-hole v6: config keys, read-only gravity.db, the blocked reply."""

    @classmethod
    def setUpClass(cls):
        cls.name = f"phcheck-test-{os.getpid()}"
        cls.addClassCleanup(subprocess.run, ["docker", "rm", "-f", cls.name], capture_output=True)
        cls.port = local_server(lambda addr, _h: _Port(addr), None).port
        subprocess.run(["docker", "run", "-d", "--name", cls.name, "-p", f"127.0.0.1:{cls.port}:53/tcp",
                        "-e", "FTLCONF_dns_upstreams=127.0.0.1#9", "-e", "FTLCONF_dns_listeningMode=ALL",
                        IMAGE], check=True, capture_output=True)
        cls.ph = pc.Pihole(cls.name)
        deadline = time.time() + 180
        while True:   # up once gravity.db has its tables (made by the first gravity run)
            try:
                cls.ph.sql("SELECT id FROM adlist LIMIT 1")
                break
            except (RuntimeError, ValueError):
                if time.time() > deadline:
                    raise
            time.sleep(2)
        # a local list with a plain and an adblock-style entry, loaded into gravity
        cls.ph.run("exec", cls.name, "sh", "-c",
                   "printf 'trk.probe.test\\n||ads.probe.test^\\n' > /etc/pihole/probe.txt"
                   " && pihole-FTL sqlite3 /etc/pihole/gravity.db \"INSERT INTO adlist (address, enabled)"
                   " VALUES ('file:///etc/pihole/probe.txt', 1)\" && pihole -g", timeout=240)

    def test_sample_and_check_against_a_real_pihole(self):
        env = {"PIHOLE_CHECK_PORT": str(self.port), "PIHOLE_CHECK_TCP": "1", "PIHOLE_CHECK_NAME": "",
               "PIHOLE_CHECK_BLOCKED": "ads.probe.test"}
        with tempfile.TemporaryDirectory() as d:
            lists = Path(d) / "adlists.txt"
            lists.write_text("file:///etc/pihole/probe.txt probe\nhttps://example.invalid/never.txt never\n")
            old = {k: os.environ.get(k) for k in env}
            os.environ.update(env)
            try:
                st = pc.sample(self.ph, "", lists)
            finally:
                for k, v in old.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v
        self.assertEqual(st["mode"], "NULL")
        self.assertTrue(st["blocking_active"])
        self.assertEqual(st["blocked_name"], "ads.probe.test")
        self.assertEqual((st["answers"], st["blocks"]), ({"local": True}, {"local": True}))
        self.assertEqual(st["lists"], {"file:///etc/pihole/probe.txt": "loaded",
                                       "https://example.invalid/never.txt": "missing"})
        with self.assertRaises(RuntimeError):   # -readonly: the check can't change gravity.db
            self.ph.sql("DELETE FROM adlist")


class _Port:
    """Finds a free port in the runner's allowed range (like local_server) without keeping it."""

    def __init__(self, addr):
        import socket
        s = socket.socket()
        s.bind(addr)
        self.port = s.getsockname()[1]
        s.close()


if __name__ == "__main__":
    unittest.main()
