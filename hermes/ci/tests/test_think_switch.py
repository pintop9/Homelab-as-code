"""think-switch (hermes/think-switch/think_switch.py): the bot's "/no_think" mark becomes Ollama's
"think": false, the marks never reach the model, everything else passes through; the copy Argo CD
deploys matches the source. Run: python3 -m unittest discover -s hermes/ci/tests"""
import http.client
import importlib.util
import json
import os
import threading
import re
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
SRC = ROOT / "hermes" / "think-switch" / "think_switch.py"
_spec = importlib.util.spec_from_file_location("think_switch", SRC)
ts = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ts)
_espec = importlib.util.spec_from_file_location("think_switch_embed", SRC.parent / "embed.py")
embed = importlib.util.module_from_spec(_espec)
_espec.loader.exec_module(embed)

OFF = {"temperature": 0.7, "top_p": 0.8}


def chat(*user, **extra):
    msgs = [{"role": "system", "content": "You are Hermes."}]
    for u in user:
        msgs += [{"role": "user", "content": u}, {"role": "assistant", "content": "ok"}]
    msgs.pop()
    return {"model": "qwen3.5:9b", "messages": msgs, "options": {"temperature": 0.6, "num_ctx": 24576}, **extra}


class Rewrite(unittest.TestCase):
    def test_quick_ask_turns_thinking_off_and_drops_the_mark(self):
        new, switch = ts.rewrite(chat("is jellyfin up?\n/no_think"), OFF)
        self.assertIs(switch, True)
        self.assertIs(new["think"], False)
        self.assertEqual(new["messages"][-1]["content"], "is jellyfin up?")
        self.assertEqual(new["options"], {"temperature": 0.7, "top_p": 0.8, "num_ctx": 24576})

    def test_think_mark_is_dropped_and_thinking_stays_default(self):
        body = chat("is jellyfin up?\n/no_think", "why does sonarr keep crashing?\n/think")
        new, switch = ts.rewrite(body, OFF)
        self.assertIs(switch, False)
        self.assertNotIn("think", new)
        self.assertEqual([m["content"] for m in new["messages"] if m["role"] == "user"],
                         ["is jellyfin up?", "why does sonarr keep crashing?"])
        self.assertEqual(new["options"], body["options"])

    def test_tool_loop_keeps_the_newest_users_choice(self):
        body = chat("what's downloading?\n/no_think")
        body["messages"] += [{"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "media_apps"}}]},
                             {"role": "tool", "content": "3 torrents"}]
        new, switch = ts.rewrite(body, OFF)
        self.assertIs(new["think"], False)
        self.assertEqual(new["messages"][-1], {"role": "tool", "content": "3 torrents"})

    def test_newest_user_message_without_a_mark_thinks(self):
        new, switch = ts.rewrite(chat("is jellyfin up?\n/no_think", "[Automatic message from the bot] handover"), OFF)
        self.assertIsNone(switch)
        self.assertNotIn("think", new)
        self.assertEqual(new["messages"][1]["content"], "is jellyfin up?")

    def test_no_mark_passes_unchanged(self):
        body = chat("hello")
        new, switch = ts.rewrite(body, OFF)
        self.assertIs(new, body)
        self.assertIsNone(switch)

    def test_request_own_think_wins(self):
        new, _ = ts.rewrite(chat("is jellyfin up?\n/no_think", think=True), OFF)
        self.assertIs(new["think"], True)
        self.assertEqual(new["options"]["temperature"], 0.6)

    def test_mark_only_on_a_line_of_its_own(self):
        new, switch = ts.rewrite(chat("what does /no_think do?"), OFF)
        self.assertIsNone(switch)
        self.assertEqual(new["messages"][-1]["content"], "what does /no_think do?")

    def test_empty_options_keep_the_modelconfigs_sampling(self):
        new, _ = ts.rewrite(chat("status\n/no_think"), {})
        self.assertIs(new["think"], False)
        self.assertEqual(new["options"], {"temperature": 0.6, "num_ctx": 24576})

    def test_off_options_from_env(self):
        with mock.patch.dict(os.environ, {"THINK_OFF_OPTIONS": '{"temperature": 0.5}'}):
            self.assertEqual(ts.off_options(), {"temperature": 0.5})
        with mock.patch.dict(os.environ, {"THINK_OFF_OPTIONS": "not json"}):
            self.assertEqual(ts.off_options(), {})
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(ts.off_options(), OFF)


class FakeOllama(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    seen: list = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        body = b'{"models": []}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    # what the fake model does when thinking is on: "ok" answers, "empty" puts it all in the thinking,
    # "late" thinks first and answers after; with think false it always answers
    mode = "ok"
    THINKING = [b'{"message":{"thinking":"The tool said 3 torrents."},"done":false}\n',
                b'{"message":{"thinking":" So the answer is 3."},"done":false}\n']
    ANSWER = [b'{"message":{"content":"Jelly"},"done":false}\n',
              b'{"message":{"content":"fin is up"},"done":true,"done_reason":"stop","prompt_eval_count":900,"eval_count":12}\n']
    DONE = [b'{"message":{"content":""},"done":true,"done_reason":"stop","prompt_eval_count":900,"eval_count":40}\n']

    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        FakeOllama.seen.append((self.path, req))
        mode = "ok" if req.get("think") is False else FakeOllama.mode
        lines = {"ok": self.ANSWER, "empty": self.THINKING + self.DONE, "late": self.THINKING + self.ANSWER}[mode]
        if req.get("stream") is False:
            msg = {"content": "" if mode == "empty" else "Jellyfin is up"}
            if mode != "ok":
                msg["thinking"] = "The tool said 3 torrents."
            body = json.dumps({"message": msg, "done": True, "done_reason": "stop"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        for line in lines:
            self.wfile.write(b"%x\r\n%s\r\n" % (len(line), line))
            self.wfile.flush()
        self.wfile.write(b"0\r\n\r\n")


# The Pi's CI runner may only reach 127.0.0.1 on TCP ports 47800-47899 (scripts/ci/install-pi-runner.sh).
def bind(handler):
    """A server for handler on the first free port in that range."""
    for port in range(47800, 47900):
        try:
            return ThreadingHTTPServer(("127.0.0.1", port), handler)
        except OSError:
            continue
    raise OSError("no free port in 47800-47899")


class Proxy(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.up = bind(FakeOllama)
        threading.Thread(target=cls.up.serve_forever, daemon=True).start()
        cls.patch = mock.patch.object(ts, "UPSTREAM", f"http://127.0.0.1:{cls.up.server_port}")
        cls.patch.start()
        cls.px = bind(ts.Handler)
        threading.Thread(target=cls.px.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.px.shutdown()
        cls.up.shutdown()
        cls.px.server_close()
        cls.up.server_close()
        cls.patch.stop()

    def call(self, method, path, body=None):
        c = http.client.HTTPConnection("127.0.0.1", self.px.server_port, timeout=10)
        data = json.dumps(body).encode() if body is not None else None
        c.request(method, path, body=data, headers={"Content-Type": "application/json"} if data else {})
        r = c.getresponse()
        return r.status, r.read()

    def test_chat_streams_back_and_upstream_sees_think_false(self):
        FakeOllama.seen.clear()
        with mock.patch.dict(os.environ, {}, clear=True):
            status, out = self.call("POST", "/api/chat", chat("is jellyfin up?\n/no_think", stream=True))
        self.assertEqual(status, 200)
        self.assertEqual([json.loads(x)["message"]["content"] for x in out.splitlines()], ["Jelly", "fin is up"])
        path, sent = FakeOllama.seen[-1]
        self.assertEqual(path, "/api/chat")
        self.assertIs(sent["think"], False)
        self.assertNotIn("/no_think", json.dumps(sent))

    def setUp(self):
        FakeOllama.mode = "ok"
        FakeOllama.seen.clear()

    def contents(self, out):
        return "".join((json.loads(x).get("message") or {}).get("content", "") for x in out.splitlines())

    def test_thinking_only_answer_is_asked_again_without_thinking(self):
        FakeOllama.mode = "empty"
        with mock.patch.dict(os.environ, {}, clear=True):
            status, out = self.call("POST", "/api/chat", chat("why is sonarr slow?\n/think", stream=True))
        self.assertEqual(status, 200)
        self.assertEqual(self.contents(out), "Jellyfin is up")
        self.assertNotIn(b"thinking", out)      # the held-back thinking chunks are dropped with the empty answer
        first, second = [r for _, r in FakeOllama.seen]
        self.assertNotIn("think", first)
        self.assertIs(second["think"], False)
        self.assertEqual(second["options"]["temperature"], 0.7)

    def test_thinking_then_answer_streams_everything(self):
        FakeOllama.mode = "late"
        status, out = self.call("POST", "/api/chat", chat("why is sonarr slow?", stream=True))
        self.assertEqual(self.contents(out), "Jellyfin is up")
        self.assertEqual(out.count(b'"thinking"'), 2)
        self.assertEqual(len(FakeOllama.seen), 1)

    def test_non_streaming_empty_answer_is_asked_again(self):
        FakeOllama.mode = "empty"
        status, out = self.call("POST", "/api/chat", chat("why?", stream=False))
        self.assertEqual(json.loads(out)["message"]["content"], "Jellyfin is up")
        self.assertEqual(len(FakeOllama.seen), 2)

    def test_rescue_off_leaves_the_empty_answer(self):
        FakeOllama.mode = "empty"
        with mock.patch.object(ts, "RESCUE", False):
            status, out = self.call("POST", "/api/chat", chat("why?", stream=True))
        self.assertEqual(self.contents(out), "")
        self.assertEqual(len(FakeOllama.seen), 1)

    def test_no_rescue_when_thinking_was_already_off(self):
        FakeOllama.mode = "empty"
        status, out = self.call("POST", "/api/chat", chat("why?", stream=True, think=False))
        self.assertEqual(len(FakeOllama.seen), 1)

    def test_tally_counts_without_text(self):
        t = ts.Tally()
        t.add({"message": {"thinking": "x <tool_call> y"}, "done": False})
        t.add({"message": {"content": ""}, "done": True, "done_reason": "stop", "prompt_eval_count": 5, "eval_count": 7})
        self.assertEqual(str(t), "answer=0ch thinking=15ch tool_calls=0 tool-call-inside-thinking done=stop prompt=5 out=7")

    def test_other_paths_pass_through(self):
        self.assertEqual(self.call("GET", "/api/tags"), (200, b'{"models": []}'))
        FakeOllama.seen.clear()
        self.call("POST", "/api/show", {"model": "qwen3.5:9b"})
        self.assertEqual(FakeOllama.seen[-1], ("/api/show", {"model": "qwen3.5:9b"}))

    def test_upstream_down_is_a_502(self):
        with mock.patch.object(ts, "UPSTREAM", "http://127.0.0.1:1"):
            status, out = self.call("GET", "/api/tags")
        self.assertEqual(status, 502)
        self.assertIn(b"can't reach Ollama", out)


class Deployed(unittest.TestCase):
    """Plain text checks (this suite runs without a YAML parser)."""
    MANIFESTS = ROOT / "hermes" / "manifests"

    def docs(self, name):
        return re.split(r"(?m)^---\s*$", (self.MANIFESTS / name).read_text(encoding="utf-8"))

    def doc(self, name, kind, meta_name):
        for d in self.docs(name):
            if re.search(rf"(?m)^kind: {kind}$", d) and re.search(rf"(?m)^  name: {re.escape(meta_name)}$", d):
                return d
        self.fail(f"no {kind}/{meta_name} in {name}")

    def test_configmap_copy_matches_the_source(self):
        self.assertEqual(embed.render(), embed.MANIFEST.read_text(),
                         "run python3 hermes/think-switch/embed.py after editing think_switch.py")
        cm = self.doc("02-ssh-mcp.yaml", "ConfigMap", "think-switch")
        body = cm.split("  think_switch.py: |\n", 1)[1]
        unindented = "".join(l[4:] if l.strip() else l for l in body.splitlines(True))
        self.assertEqual(unindented.rstrip("\n"), SRC.read_text().rstrip("\n"))

    def test_hermes_goes_through_it_and_the_coder_does_not(self):
        host = lambda n: re.search(r"(?m)^\s+host:\s*(\S+)", self.doc("01-modelconfig.yaml", "ModelConfig", n)).group(1)
        self.assertEqual(host("hermes3-ollama"), "http://think-switch.hermes-tools.svc.cluster.local:11434")
        self.assertEqual(host("coder-ollama"), "http://ollama.ollama.svc.cluster.local:11434")

    def test_service_and_deployment_listen_where_the_modelconfig_points(self):
        svc = self.doc("02-ssh-mcp.yaml", "Service", "think-switch")
        dep = self.doc("02-ssh-mcp.yaml", "Deployment", "think-switch")
        tools = self.doc("02-ssh-mcp.yaml", "Deployment", "hermes-ssh")
        self.assertIn("namespace: hermes-tools", svc)
        self.assertIn("port: 11434", svc)
        self.assertIn('{name: PORT, value: "11434"}', dep)
        # same image as the tool server, so the image workflow's pin keeps both in step
        image = lambda d: re.search(r"(?m)^\s+image:\s*(\S+)", d).group(1)
        self.assertEqual(image(dep), image(tools))

    def test_pod_restarts_when_the_script_changes(self):
        dep = self.doc("02-ssh-mcp.yaml", "Deployment", "think-switch")
        self.assertIn(f'think-switch/script-sha256: "{embed.digest()}"', dep,
                      "run python3 hermes/think-switch/embed.py after editing think_switch.py")


if __name__ == "__main__":
    unittest.main()
