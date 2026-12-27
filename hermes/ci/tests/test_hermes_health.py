"""hermes-health.py: what counts as down, when it tells you, and the deploy wait (no network).
Run: python3 -m unittest discover -s hermes/ci/tests"""
import argparse
import importlib.util
import os
import tempfile
import time
import types
import unittest
from unittest import mock
from pathlib import Path

_p = Path(__file__).resolve().parent.parent / "hermes-health.py"
_spec = importlib.util.spec_from_file_location("hermes_health", _p)
hh = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hh)


def healthy(rev="abc1234", sync="Synced", health="Healthy"):
    return {"cluster": {"ok": True}, "nodes": [{"name": "minikube", "ready": True}],
            "agents": [{"name": "hermes", "ready": True}, {"name": "coder", "ready": False, "reason": "Building"}],
            "pods": {"kagent": {"ready": 4, "total": 4, "bad": []}, "hermes-tools": {"ready": 2, "total": 2, "bad": []},
                     "argocd": {"ready": 6, "total": 7, "bad": ["x: CrashLoopBackOff"]}},
            "argocd": {"app": "hermes", "sync": sync, "health": health, "revision": rev}}


def args(**kw):
    d = dict(deploy="", status_url="s", a2a_url="a", agent="kagent/hermes", ask="who-are-you", timeout=5,
             slow=120, probe_hours=24, tries=3, gap=1, deploy_wait=60, poll=20, remind_hours=12, state="")
    d.update(kw)
    return argparse.Namespace(**d)


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


class ProblemsTests(unittest.TestCase):
    def test_healthy_ignores_coder_and_argocd_pods(self):
        self.assertEqual(hh.problems(healthy()), [])

    def test_no_answer_is_down(self):
        self.assertIn("hermes-status", hh.problems(None)[0])

    def test_minikube_down_says_only_that(self):
        self.assertEqual(len(hh.problems({"cluster": {"ok": False, "error": "connection refused"}})), 1)

    def test_dec_11_outage(self):
        st = healthy(sync="Unknown")
        st["agents"][0] = {"name": "hermes", "ready": False, "reason": "GoldenBuildFailed"}
        st["pods"]["kagent"] = {"ready": 3, "total": 4, "bad": ["hermes-0: ImagePullBackOff"]}
        why = hh.problems(st)
        self.assertEqual(len(why), 3)
        self.assertTrue(any("GoldenBuildFailed" in w for w in why))
        self.assertTrue(any("ImagePullBackOff" in w for w in why))
        self.assertTrue(any("internet" in w for w in why))

    def test_missing_agent(self):
        st = healthy()
        st["agents"] = []
        self.assertIn("missing", hh.problems(st)[0])

    def test_empty_or_missing_core_namespace(self):
        st = healthy()
        st["pods"]["hermes-tools"] = {"ready": 0, "total": 0, "bad": []}
        self.assertEqual(hh.problems(st), ["no pods in hermes-tools"])
        del st["pods"]["hermes-tools"]
        self.assertIn("hermes-tools", hh.problems(st)[0])

    def test_degraded(self):
        self.assertEqual(hh.problems(healthy(health="Degraded")), ["Argo CD says Degraded"])


class DecideTests(unittest.TestCase):
    def test_once_then_reminder_then_back(self):
        st = {}
        self.assertIn("down", hh.decide(st, ["x"], 0, 12))
        self.assertIsNone(hh.decide(st, ["x"], 3600, 12))
        self.assertIn("still down", hh.decide(st, ["x"], 13 * 3600, 12))
        self.assertIn("healthy again", hh.decide(st, [], 14 * 3600, 12))
        self.assertIsNone(hh.decide(st, [], 15 * 3600, 12))
        self.assertEqual(st, {})


class RunBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = os.path.join(self.tmp.name, "state.json")
        self.sent = []
        self.telegram_up = True
        self.asked = []
        self.clock = Clock()
        self.locate = lambda why: ("", [])
        self.hops = [("", [])]           # what each look at the model link sees (the last one repeats)
        self.fixed = []
        self.fix_ok = True

    def check(self):
        return self.hops.pop(0) if len(self.hops) > 1 else self.hops[0]

    def fix(self, hop):
        self.fixed.append(hop)
        return (True, f"did {hop}") if self.fix_ok else (False, hh.NOT_INSTALLED)

    def ask(self, ok=True, seconds=14.0):
        def f(*a):
            self.asked.append(a)
            return {"id": "who-are-you", "ok": ok, "seconds": seconds, "why": "" if ok else "timeout"}
        return f

    def run_(self, statuses, ask=None, compare=lambda e, r: False, **kw):
        seq = list(statuses)
        get = lambda url: seq.pop(0) if len(seq) > 1 else seq[0]  # noqa: E731
        return hh.run(args(state=self.state, **kw), sleep=self.clock.sleep, now=self.clock, get_status=get,
                      ask=ask or self.ask(), send=self.send, compare=compare,
                      locate=self.locate, check=self.check, fix=self.fix)

    def send(self, text):
        if self.telegram_up:
            self.sent.append(text)
        return self.telegram_up


class RunTests(RunBase):
    def test_off_answer_is_a_note_not_down(self):
        def ask(*a):
            return {"id": "who-are-you", "ok": True, "seconds": 10.0, "why": "used a tool"}
        self.assertEqual(self.run_([healthy()], ask=ask), 0)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("failed its check: used a tool", self.sent[0])

    def test_failed_alerts_are_sent_on_the_next_run(self):
        st = healthy()
        st["cluster"] = {"ok": False, "error": "refused"}
        self.telegram_up = False
        self.assertEqual(self.run_([st]), 1)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.run_([healthy()], probe_hours=0), 0)   # recovery also fails to send
        self.assertEqual(self.sent, [])
        self.telegram_up = True
        self.clock.t += 3600
        self.assertEqual(self.run_([healthy()], probe_hours=0), 0)
        self.assertEqual(len(self.sent), 2)                           # both, in order, marked late
        self.assertIn("down", self.sent[0])
        self.assertIn("healthy again", self.sent[1])
        self.assertIn("sent late", self.sent[0])
        self.assertEqual(self.run_([healthy()], probe_hours=0), 0)
        self.assertEqual(len(self.sent), 2)                           # nothing sent twice

    def test_undelivered_alerts_expire_after_a_day(self):
        st = healthy()
        st["cluster"] = {"ok": False, "error": "refused"}
        self.telegram_up = False
        self.run_([st])
        self.telegram_up = True
        self.clock.t += 25 * 3600
        self.run_([st], remind_hours=0)
        self.assertEqual(self.sent, [])

    def test_rollout_blip_is_not_down(self):
        bad = healthy()
        bad["agents"][0]["ready"] = False
        self.assertEqual(self.run_([bad, healthy()], probe_hours=0), 0)
        self.assertEqual(self.sent, [])

    def test_down_alerts_once(self):
        st = healthy()
        st["cluster"] = {"ok": False, "error": "refused"}
        self.assertEqual(self.run_([st]), 1)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.asked, [])           # no question while down
        self.assertEqual(self.run_([st]), 1)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.run_([healthy()], probe_hours=0), 0)
        self.assertIn("healthy again", self.sent[-1])

    def test_daily_question_quiet_unless_slow(self):
        self.assertEqual(self.run_([healthy()]), 0)
        self.assertEqual((len(self.asked), self.sent), (1, []))
        self.assertEqual(self.run_([healthy()]), 0)
        self.assertEqual(len(self.asked), 1)       # not again within 24 h
        self.clock.t += 25 * 3600
        self.assertEqual(self.run_([healthy()], ask=self.ask(seconds=200)), 0)
        self.assertIn("slow", self.sent[-1])

    def test_failed_question_is_down(self):
        self.assertEqual(self.run_([healthy()], ask=self.ask(ok=False)), 1)
        self.assertIn("test question", self.sent[-1])

    def test_failed_question_is_asked_again_before_recovery(self):
        self.assertEqual(self.run_([healthy()], ask=self.ask(ok=False)), 1)
        self.clock.t += 3600
        self.assertEqual(self.run_([healthy()], ask=self.ask(ok=False)), 1)   # asked again, still down
        self.assertEqual(len(self.asked), 2)
        self.assertEqual(len(self.sent), 1)                                   # no second alert yet
        self.clock.t += 3600
        self.assertEqual(self.run_([healthy()]), 0)
        self.assertEqual(len(self.asked), 3)
        self.assertIn("healthy again", self.sent[-1])

    def test_failed_deploy_question_rechecked_even_without_daily_question(self):
        self.assertEqual(self.run_([healthy(rev="abc1234")], deploy="abc1234", ask=self.ask(ok=False)), 1)
        self.assertEqual(self.run_([healthy()], ask=self.ask(ok=False), probe_hours=0), 1)
        self.assertEqual(len(self.asked), 2)

    def test_deploy_waits_for_sync_then_times(self):
        old, new = healthy(rev="0000000"), healthy(rev="abc1234")
        self.assertEqual(self.run_([old, old, new], deploy="abc1234def"), 0)
        self.assertEqual(len(self.asked), 1)
        self.assertIn("🚀", self.sent[-1])
        self.assertIn("14 s", self.sent[-1])

    def test_deploy_prints_progress_as_it_goes(self):
        import contextlib
        import io
        old, new = healthy(rev="0000000", sync="OutOfSync"), healthy(rev="abc1234")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.run_([old, new], deploy="abc1234def")
        text = out.getvalue()
        self.assertIn("waiting up to 1 min for Argo CD to sync abc1234", text)
        self.assertIn("0m 00s of 1 min: Argo CD on 0000000, OutOfSync · Healthy, not yet abc1234", text)
        self.assertIn("synced, Hermes Ready", text)
        self.assertIn("asking Hermes the test question 'who-are-you' (limit 5 s)", text)
        self.assertIn("answered in 14 s", text)
        self.assertIn("sent to Telegram", text)

    def test_progress_says_when_telegram_failed(self):
        import contextlib
        import io
        self.telegram_up = False
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.run_([healthy(rev="0000000")], deploy="abc1234")
        self.assertIn("not up: Telegram didn't take it", out.getvalue())
        self.assertNotIn("sent to Telegram", out.getvalue())

    def test_deploy_later_commit_counts(self):
        self.assertEqual(self.run_([healthy(rev="fff0000")], deploy="abc1234",
                                   compare=lambda e, r: (e, r) == ("abc1234", "fff0000")), 0)

    def test_deploy_never_synced(self):
        self.assertEqual(self.run_([healthy(rev="0000000")], deploy="abc1234"), 1)
        self.assertIn("didn't sync", self.sent[-1])
        self.assertEqual(self.asked, [])

    def test_deploy_agent_not_ready(self):
        st = healthy(rev="abc1234")
        st["agents"][0] = {"name": "hermes", "ready": False, "reason": "GoldenBuildFailed"}
        self.assertEqual(self.run_([st], deploy="abc1234"), 1)
        self.assertIn("GoldenBuildFailed", self.sent[-1])


class QuestionTests(unittest.TestCase):
    def test_default_question_exists_and_needs_no_tools(self):
        q = hh.question("who-are-you")
        self.assertTrue(q.get("tools_none"))



class ProbeTest(unittest.TestCase):
    def probe(self, ask, timeout=300):
        ev = types.SimpleNamespace(ask=ask, score=lambda q, text, tools: [])
        with mock.patch.object(hh, "_load_evals", return_value=ev):
            return hh.probe("http://x", "kagent/hermes", "who-are-you", timeout)

    def test_answer(self):
        r = self.probe(lambda *a: ("I'm Hermes", [], 12.0, {"state": "completed"}))
        self.assertTrue(r["ok"])

    def test_failed_task_with_text_is_not_an_answer(self):
        r = self.probe(lambda *a: ("model error: out of memory", [], 3.0, {"state": "failed"}))
        self.assertFalse(r["ok"])
        self.assertIn("ended failed", r["why"])

    def test_one_deadline_for_the_whole_question(self):
        def slow(*a):
            time.sleep(1)
            return ("late", [], 1.0, {"state": "completed"})
        r = self.probe(slow, timeout=-29.9)
        self.assertFalse(r["ok"])
        self.assertIn("no answer within", r["why"])


class OllamaPathTest(unittest.TestCase):
    REFUSED = 'the A2A task ended failed: llm error response (code API_ERROR): "503 Service Unavailable: connection refused"'

    def path(self, up, why=REFUSED, wsl=True, gw="172.26.192.1"):
        seen = []

        def answers(url):
            seen.append(url)
            return any(u in url for u in up)
        return hh.ollama_path(why, answers=answers, gateway=lambda: gw, wsl=lambda: wsl), seen

    def test_other_failures_are_left_alone(self):
        lines, seen = self.path([], why="no answer within 330 s")
        self.assertEqual((lines, seen), ([], []))

    def test_windows_ollama_down(self):
        lines, _ = self.path([])
        self.assertEqual(len(lines), 1)
        self.assertIn("172.26.192.1:11434", lines[0])
        self.assertIn("Hermes Ollama", lines[0])

    def test_relay_down(self):
        lines, _ = self.path(["172.26.192.1:11434"])
        self.assertIn("hermes-ollama-relay", lines[0])

    def test_redirect_missing(self):
        lines, _ = self.path(["172.26.192.1:11434", ":11435"])
        self.assertIn("hermes-ollama-redirect", lines[0])

    def test_relay_answering_means_ollama_answers(self):
        self.assertEqual(hh.model_hops(lambda u: ":11435" in u, lambda: "", lambda: True), ("", []))

    def test_linux_host(self):
        self.assertEqual(self.path(["192.168.49.1:11434"], wsl=False)[0], [])
        self.assertIn("systemctl restart ollama", self.path([], wsl=False)[0][0])

    def test_gateway_from_route_table(self):
        with tempfile.NamedTemporaryFile("w", suffix="route", delete=False) as f:
            f.write("Iface\tDestination\tGateway\tFlags\n"
                    "eth0\t00000000\t01C01AAC\t0003\n"
                    "eth0\t00C01AAC\t00000000\t0001\n")
        self.addCleanup(os.unlink, f.name)
        self.assertEqual(hh._gateway(f.name), "172.26.192.1")

    def test_alert_names_the_broken_hop(self):
        t = RunTests("test_off_answer_is_a_note_not_down")
        t.setUp()
        self.addCleanup(t.doCleanups)
        t.locate = lambda why: ("", ["the relay in WSL doesn't answer"])

        def ask(*a):
            return {"id": "who-are-you", "ok": False, "seconds": 3.0, "why": self.REFUSED}
        self.assertEqual(t.run_([healthy()], ask=ask), 1)
        self.assertIn("• the relay in WSL doesn't answer", t.sent[0])


RELAY = ("relay", ["the relay in WSL doesn't answer"])
OLLAMA = ("ollama", ["Ollama on Windows doesn't answer"])
OK = ("", [])


class HealTests(RunBase):
    """The model link fixes itself: Telegram only hears when the fix didn't work."""
    REFUSED = OllamaPathTest.REFUSED

    def test_healthy_link_is_left_alone(self):
        self.assertEqual(self.run_([healthy()], probe_hours=0), 0)
        self.assertEqual((self.fixed, self.sent), ([], []))

    def test_relay_restarted_quietly(self):
        self.hops = [RELAY, OK]
        self.assertEqual(self.run_([healthy()], probe_hours=0), 0)
        self.assertEqual(self.fixed, ["relay"])
        self.assertEqual(self.sent, [])
        st = hh.load_state(Path(self.state))
        self.assertIn("relay", st["fixes"][0]["tried"][0])
        self.assertFalse(st.get("down"))

    def test_fixer_missing_alerts_with_what_was_tried(self):
        self.hops = [RELAY]
        self.fix_ok = False
        self.assertEqual(self.run_([healthy()], probe_hours=0), 1)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("the relay in WSL doesn't answer", self.sent[0])
        self.assertIn("tried to restart the relay", self.sent[0])
        self.assertIn("install-pc-runner.sh --refresh", self.sent[0])

    def test_relay_still_down_after_restart(self):
        self.hops = [RELAY]
        self.assertEqual(self.run_([healthy()], probe_hours=0), 1)
        self.assertEqual(self.fixed, ["relay"])
        self.assertIn("still not answering after 120 s", self.sent[0])
        self.assertEqual(self.asked, [])           # no question while the link is down

    def test_ollama_started_then_relay_restarted(self):
        self.hops = [OLLAMA, OLLAMA, RELAY, OK]
        self.assertEqual(self.run_([healthy()], probe_hours=0), 0)
        self.assertEqual(self.fixed, ["ollama", "relay"])
        self.assertEqual(self.sent, [])

    def test_each_hop_tried_once(self):
        self.hops = [OLLAMA, RELAY, OLLAMA]
        self.assertEqual(self.run_([healthy()], probe_hours=0), 1)
        self.assertEqual(self.fixed, ["ollama", "relay"])

    def test_native_ollama_restarted_quietly(self):
        # native Linux (Pop!_OS, Omarchy): Ollama runs on the host, the fixer restarts ollama.service
        self.hops = [("host", ["Ollama doesn't answer on 192.168.49.1:11434"]), OK]
        self.assertEqual(self.run_([healthy()], probe_hours=0), 0)
        self.assertEqual(self.fixed, ["host"])
        self.assertEqual(self.sent, [])

    def test_native_ollama_still_down_alerts(self):
        self.hops = [("host", ["Ollama doesn't answer on 192.168.49.1:11434"])]
        self.assertEqual(self.run_([healthy()], probe_hours=0), 1)
        self.assertEqual(self.fixed, ["host"])
        self.assertIn("192.168.49.1:11434", self.sent[0])
        self.assertIn("restart Ollama", self.sent[0])

    def test_cluster_down_is_not_a_link_fix(self):
        st = healthy()
        st["cluster"] = {"ok": False, "error": "refused"}
        self.hops = [RELAY]
        self.assertEqual(self.run_([st]), 1)
        self.assertEqual(self.fixed, [])

    def refused_then(self, *oks):
        seq = list(oks)

        def ask(*a):
            self.asked.append(a)
            ok = seq.pop(0)
            return {"id": "who-are-you", "ok": ok, "seconds": 3.0, "why": "" if ok else self.REFUSED}
        return ask

    def test_redirect_fixed_then_question_answers(self):
        self.locate = lambda why: ("redirect", ["the bridge redirect is likely missing"])
        self.assertEqual(self.run_([healthy()], ask=self.refused_then(False, True)), 0)
        self.assertEqual(self.fixed, ["redirect"])
        self.assertEqual(len(self.asked), 2)
        self.assertEqual(self.sent, [])

    def test_fix_runs_but_question_still_fails(self):
        self.locate = lambda why: ("redirect", ["the bridge redirect is likely missing"])
        self.assertEqual(self.run_([healthy()], ask=self.refused_then(False, False)), 1)
        self.assertIn("tried: restart the bridge redirect (hermes-ollama-redirect): done", self.sent[0])
        self.assertIn("redirect is likely missing", self.sent[0])

    def test_deploy_heals_and_says_so(self):
        self.locate = lambda why: RELAY
        self.hops = [OK]
        self.assertEqual(self.run_([healthy(rev="abc1234")], deploy="abc1234",
                                   ask=self.refused_then(False, True)), 0)
        self.assertEqual(self.fixed, ["relay"])
        self.assertIn("🚀", self.sent[-1])
        self.assertIn("after a fix (restart the relay", self.sent[-1])

    def test_deploy_heal_fails(self):
        self.locate = lambda why: RELAY
        self.hops = [RELAY]
        self.fix_ok = False
        self.assertEqual(self.run_([healthy(rev="abc1234")], deploy="abc1234",
                                   ask=self.refused_then(False)), 1)
        self.assertIn("🩺", self.sent[-1])
        self.assertIn("tried to restart the relay", self.sent[-1])


class LocateTest(unittest.TestCase):
    def test_not_about_the_model(self):
        self.assertEqual(hh.locate("no answer within 330 s", check=lambda: RELAY), ("", []))

    def test_visible_hop_wins(self):
        self.assertEqual(hh.locate(OllamaPathTest.REFUSED, check=lambda: RELAY, wsl=lambda: True)[0], "relay")

    def test_redirect_when_the_rest_answers(self):
        self.assertEqual(hh.locate(OllamaPathTest.REFUSED, check=lambda: OK, wsl=lambda: True)[0], "redirect")
        self.assertEqual(hh.locate(OllamaPathTest.REFUSED, check=lambda: OK, wsl=lambda: False), ("", []))


class HealRequestTest(unittest.TestCase):
    """The client side of /run/hermes-heal.sock, against a fake helper."""

    def serve(self, reply):
        import socket
        import threading
        d = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(d, ignore_errors=True))
        path = os.path.join(d, "heal.sock")
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(path)
        srv.listen(1)
        self.got = []

        def one():
            c, _ = srv.accept()
            with c:
                self.got.append(c.recv(100))
                c.sendall(reply)
            srv.close()
        threading.Thread(target=one, daemon=True).start()
        return path

    def test_ok(self):
        path = self.serve(b"ok restarted hermes-ollama-relay (user owner)\n")
        self.assertEqual(hh.heal_request("relay", sock=path, timeout=5),
                         (True, "restarted hermes-ollama-relay (user owner)"))
        self.assertEqual(self.got, [b"relay\n"])

    def test_error(self):
        path = self.serve(b"error already tried 3 min ago\n")
        self.assertEqual(hh.heal_request("relay", sock=path, timeout=5), (False, "already tried 3 min ago"))

    def test_not_installed(self):
        self.assertEqual(hh.heal_request("relay", sock="/nonexistent/heal.sock"), (False, hh.NOT_INSTALLED))


class HealHelperTest(unittest.TestCase):
    """hermes-heal.sh itself (the root side), with stub commands: one word in, one fixed command out."""
    SH = Path(__file__).resolve().parent.parent / "hermes-heal.sh"

    def setUp(self):
        import shutil
        if not shutil.which("bash"):
            self.skipTest("no bash")
        self.d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.d, ignore_errors=True)
        self.bin = self.d / "bin"
        self.bin.mkdir()
        self.log = self.d / "calls"
        for name in ("systemctl", "runuser"):
            self.stub(name)
        self.stub("schtasks.exe")
        (self.d / "wsl").mkdir()
        (self.d / "conf").write_text("HEAL_USER=root\n")

    def stub(self, name, code=0):
        f = self.bin / name
        f.write_text(f'#!/bin/sh\necho "{name} $*" >> "{self.log}"\nexit {code}\n')
        f.chmod(0o755)

    def run_(self, word, **env):
        import subprocess
        e = {"PATH": f"{self.bin}:{os.environ.get('PATH', '/usr/bin:/bin')}", "STATE_DIRECTORY": str(self.d / "state"),
             "HERMES_HEAL_CONF": str(self.d / "conf"), "HERMES_HEAL_SCHTASKS": str(self.bin / "schtasks.exe"),
             "HERMES_HEAL_WSL_RUN": str(self.d / "wsl"), **env}
        p = subprocess.run(["bash", str(self.SH)], input=word, text=True, capture_output=True, env=e, timeout=30)
        calls = self.log.read_text() if self.log.exists() else ""
        return p.stdout.strip(), calls

    def test_unknown_word_refused(self):
        for w in ("", "rm -rf /\n", "relay; reboot\n", "redirect extra\n", "RELAY\n"):
            out, calls = self.run_(w)
            self.assertTrue(out.startswith("error unknown request"), (w, out))
            self.assertEqual(calls, "")

    def test_redirect(self):
        out, calls = self.run_("redirect\n")
        self.assertEqual(out, "ok restarted hermes-ollama-redirect")
        self.assertEqual(calls, "systemctl restart hermes-ollama-redirect.service\n")

    def test_cooldown(self):
        self.run_("redirect\n")
        out, calls = self.run_("redirect\n")
        self.assertIn("error already tried 0 min ago", out)
        self.assertEqual(calls.count("systemctl"), 1)
        out, _ = self.run_("redirect\n", HERMES_HEAL_COOLDOWN="0")
        self.assertEqual(out, "ok restarted hermes-ollama-redirect")

    def test_failed_command_is_an_error(self):
        self.stub("systemctl", code=1)
        out, _ = self.run_("redirect\n")
        self.assertTrue(out.startswith("error systemctl restart hermes-ollama-redirect failed"), out)

    def test_relay_needs_a_user(self):
        (self.d / "conf").write_text("HEAL_USER=\n")
        out, calls = self.run_("relay\n")
        self.assertIn("no HEAL_USER", out)
        self.assertEqual(calls, "")

    def test_relay_bad_user_line_is_ignored(self):
        (self.d / "conf").write_text("HEAL_USER=root;reboot\n")
        out, calls = self.run_("relay\n")
        self.assertIn("no HEAL_USER", out)
        self.assertEqual(calls, "")

    def test_ollama_needs_interop(self):
        out, calls = self.run_("ollama\n")
        self.assertIn("no WSL interop socket", out)
        self.assertEqual(calls, "")

    def test_ollama_starts_the_task(self):
        (self.d / "wsl" / "42_interop").touch()
        out, calls = self.run_("ollama\n")
        self.assertEqual(out, "ok started the 'Hermes Ollama' task on Windows")
        self.assertEqual(calls, "schtasks.exe /Run /TN Hermes Ollama\n")


class ArgoReadTest(unittest.TestCase):
    def test_argo_read_error_is_a_problem(self):
        st = healthy()
        st["argocd"] = {"app": "hermes", "error": "forbidden"}
        self.assertTrue(any("Argo CD" in w for w in hh.problems(st)))

class SparseCheckoutTest(unittest.TestCase):
    """The PC runner checks out only hermes-health.yml's sparse-checkout list: everything the check
    imports must be in it (#309's hermes_quick import wasn't, and every after-deploy run failed)."""

    ROOT = Path(__file__).resolve().parents[3]
    WF = ROOT / ".github" / "workflows" / "hermes-health.yml"

    def patterns(self):
        lines = self.WF.read_text().splitlines()
        i = next(n for n, l in enumerate(lines) if l.strip() == "sparse-checkout: |")
        indent = len(lines[i + 1]) - len(lines[i + 1].lstrip())
        out = []
        for l in lines[i + 1:]:
            if not l.strip() or len(l) - len(l.lstrip()) < indent:
                break
            out.append(l.strip())
        return out

    def test_cone_mode_off(self):
        self.assertIn("sparse-checkout-cone-mode: false", self.WF.read_text())

    def test_check_loads_from_the_sparse_files_alone(self):
        import shutil
        import subprocess
        import sys
        pats = self.patterns()
        self.assertTrue(pats)
        tracked = subprocess.run(["git", "ls-files"], cwd=self.ROOT, capture_output=True, text=True,
                                 check=True).stdout.splitlines()
        with tempfile.TemporaryDirectory() as tmp:
            for p in pats:
                self.assertTrue(p.startswith("/"), f"anchor {p!r} with a leading /")
                hits = [f for f in tracked if (f.startswith(p[1:]) if p.endswith("/") else f == p[1:])]
                self.assertTrue(hits, f"{p!r} matches no tracked file")
                for f in hits:
                    dst = Path(tmp) / f
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(self.ROOT / f, dst)
            code = ("import importlib.util, sys; p = sys.argv[1]; "
                    "s = importlib.util.spec_from_file_location('hh', p); m = importlib.util.module_from_spec(s); "
                    "s.loader.exec_module(m); m._load_evals(); print('ok')")
            r = subprocess.run([sys.executable, "-I", "-c", code, str(Path(tmp) / "hermes/ci/hermes-health.py")],
                               cwd=tmp, capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr[-800:])


if __name__ == "__main__":
    unittest.main()
