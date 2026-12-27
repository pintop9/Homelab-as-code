#!/usr/bin/env python3
"""think-switch: a small proxy between kagent and Ollama that brings back "quick asks" on qwen3.5.

qwen3 had a soft switch: an ask ending in "/no_think" made it skip its thinking step. qwen3.5 has none.
Its thinking is set per request with Ollama's "think" field, and kagent never sends that field, so
Ollama's default (think on) applies to every ask. The Telegram bot still marks quick asks the old way
(scripts/gsbot/hermes_quick.py: "/no_think" or "/think" on a line of its own at the end of the owner's
message). This proxy turns that mark into the field:

- POST /api/chat: every line that is exactly "/no_think" or "/think" is removed from the user
  messages, so the model never sees the marks. When the newest user message carried "/no_think" (and
  the request sets no "think" of its own), the request gets "think": false, plus Qwen's sampling for
  non-thinking mode (THINK_OFF_OPTIONS). The whole tool loop of that ask follows it: kagent sends the
  conversation again after each tool call, and the newest user message is still the ask.
- Empty answers: with thinking on, qwen3.5 sometimes puts its whole reply in the thinking (no answer
  text, no tool call). kagent drops the thinking, so Hermes replies with nothing (seen in the evals on
  2026-12-22, mostly after a tool call). The proxy holds back chunks that carry only thinking until
  answer text or a tool call shows up, then streams as usual; if none does, it asks Ollama once more
  with thinking off and sends that answer instead (RESCUE_EMPTY=off turns this off).
- Anything else (other paths, other methods) goes to Ollama unchanged, and Ollama's answers stream back
  unchanged apart from that hold-back.

Env: UPSTREAM (Ollama, default http://ollama.ollama.svc.cluster.local:11434), PORT (default 11434),
THINK_OFF_OPTIONS (JSON object, default {"temperature": 0.7, "top_p": 0.8}; {} keeps the ModelConfig's),
RESCUE_EMPTY (on/off, default on).
Logs one line per chat request: think on/off, the model, and what came back (sizes of the answer and the
thinking, tool calls, a tool call written inside the thinking, done reason, token counts, any rescue),
never message text:  kubectl -n hermes-tools logs deploy/think-switch
Standard library only: it runs from a ConfigMap in the hermes-ssh-mcp image (hermes/manifests/02-ssh-mcp.yaml
embeds a copy of this file; hermes/ci/tests/test_think_switch.py checks the two match).
"""
from __future__ import annotations

import http.client
import json
import os
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

OFF, ON = "/no_think", "/think"
UPSTREAM = os.environ.get("UPSTREAM", "http://ollama.ollama.svc.cluster.local:11434").rstrip("/")
PORT = int(os.environ.get("PORT", "11434"))
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer",
       "transfer-encoding", "upgrade", "host", "content-length"}


def off_options() -> dict:
    try:
        v = json.loads(os.environ.get("THINK_OFF_OPTIONS") or '{"temperature": 0.7, "top_p": 0.8}')
        return v if isinstance(v, dict) else {}
    except ValueError:
        return {}


def _strip(content: str) -> tuple[str, bool | None]:
    """content without its switch lines, and the last switch in it (True = /no_think, False = /think)."""
    switch, keep = None, []
    for line in content.split("\n"):
        s = line.strip()
        if s in (OFF, ON):
            switch = s == OFF
        else:
            keep.append(line)
    return ("\n".join(keep).rstrip() if switch is not None else content), switch


def rewrite(body: dict, extra: dict | None = None) -> tuple[dict, bool | None]:
    """The /api/chat request as it should reach Ollama, and what the newest user message asked for
    (True = no thinking, False = thinking, None = no mark). The input dict is not changed."""
    msgs = body.get("messages")
    if not isinstance(msgs, list):
        return body, None
    out, last, changed = [], None, False
    for m in msgs:
        if isinstance(m, dict) and m.get("role") == "user" and isinstance(m.get("content"), str):
            text, switch = _strip(m["content"])
            last = switch
            if switch is not None:
                m, changed = {**m, "content": text}, True
        out.append(m)
    if not changed:
        return body, None
    new = {**body, "messages": out}
    if last is True and "think" not in body:
        new["think"] = False
        opts = extra if extra is not None else off_options()
        if opts:
            new["options"] = {**(body.get("options") or {}), **opts}
    return new, last


RESCUE = os.environ.get("RESCUE_EMPTY", "on").lower() != "off"


def _json(data: bytes):
    try:
        v = json.loads(data)
        return v if isinstance(v, dict) else None
    except ValueError:
        return None


def answered(obj: dict) -> bool:
    """A chunk (or a whole answer) that carries answer text or a tool call; thinking alone doesn't count."""
    msg = obj.get("message") or {}
    return bool((msg.get("content") or "").strip()) or bool(msg.get("tool_calls"))


class Tally:
    """What came back, for the log: sizes and counts only, never text."""

    def __init__(self):
        self.lines = 0
        self.text = self.thinking = self.tools = 0
        self.tool_in_thinking = False
        self.done = self.status = None
        self.prompt = self.out = 0
        self.retry = None

    def add(self, obj, retry: bool = False):
        if obj is None:
            return
        if retry:
            if self.retry is None:
                self.retry = Tally()
            self.retry.add(obj)
            return
        self.lines += 1
        msg = obj.get("message") or {}
        self.text += len(msg.get("content") or "")
        th = msg.get("thinking") or ""
        self.thinking += len(th)
        self.tool_in_thinking = self.tool_in_thinking or "<tool_call>" in th or "<function=" in th
        self.tools += len(msg.get("tool_calls") or [])
        if obj.get("done"):
            self.done = obj.get("done_reason")
            self.prompt = obj.get("prompt_eval_count") or 0
            self.out = obj.get("eval_count") or 0
        if obj.get("error"):
            self.done = "error"

    def __str__(self):
        out = (f"answer={self.text}ch thinking={self.thinking}ch tool_calls={self.tools}"
               f"{' tool-call-inside-thinking' if self.tool_in_thinking else ''}"
               f" done={self.done} prompt={self.prompt} out={self.out}")
        if self.status and self.status != 200:
            out += f" status={self.status}"
        if self.retry is not None:
            out += f" | retry: {self.retry}"
        return out


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "think-switch"

    def log_message(self, fmt, *args):   # quiet: one line per chat from _proxy, nothing per request
        pass

    def _body(self) -> bytes:
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            data = b""
            while True:
                size = int(self.rfile.readline().split(b";")[0].strip() or b"0", 16)
                if size == 0:
                    while self.rfile.readline() not in (b"\r\n", b"\n", b""):
                        pass
                    return data
                data += self.rfile.read(size)
                self.rfile.readline()
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    def _open(self, body: bytes):
        """Send this request (with body) to Ollama; (conn, resp), or None after answering 502 ourselves."""
        up = urlsplit(UPSTREAM)
        conn = http.client.HTTPConnection(up.hostname, up.port or 80, timeout=900)
        headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP}
        headers["Content-Length"] = str(len(body))
        try:
            conn.request(self.command, (up.path or "") + self.path, body=body if body else None, headers=headers)
            return conn, conn.getresponse()
        except OSError as e:
            conn.close()
            msg = f"think-switch: can't reach Ollama at {UPSTREAM} ({e})".encode()
            self.send_response(502)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(msg)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(msg)
            print(f"{self.command} {self.path}: upstream error {e}", file=sys.stderr, flush=True)
            return None

    def _head(self, resp, chunked: bool | None = None):
        """Status and headers as Ollama sent them; chunked (no Content-Length) when the body is streamed."""
        self.send_response(resp.status, resp.reason)
        length = resp.getheader("Content-Length")
        for k, v in resp.getheaders():
            if k.lower() not in HOP:
                self.send_header(k, v)
        if chunked is None:
            chunked = length is None
        if chunked:
            self.send_header("Transfer-Encoding", "chunked")
        else:
            self.send_header("Content-Length", length or "0")
        self.send_header("Connection", "close")
        self.end_headers()
        return chunked

    def _write(self, data: bytes, chunked: bool):
        if data:
            self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data) if chunked else data)
            self.wfile.flush()

    def _end(self, chunked: bool):
        if chunked:
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()

    def _relay(self, resp):
        """Ollama's answer, byte for byte as it streams."""
        chunked = self._head(resp)
        while True:
            chunk = resp.read1(65536)
            if not chunk:
                break
            self._write(chunk, chunked)
        self._end(chunked)

    def _proxy(self):
        self.close_connection = True
        body = self._body()
        req = None
        if self.command == "POST" and self.path.split("?")[0] == "/api/chat" and body:
            try:
                req = json.loads(body)
            except ValueError:
                req = None
        if not isinstance(req, dict):
            opened = self._open(body)
            if opened:
                conn, resp = opened
                try:
                    self._relay(resp)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                finally:
                    conn.close()
            return
        new, switch = rewrite(req)
        t0 = time.time()
        seen = Tally()
        try:
            rescued = self._chat(new, seen)
        except (BrokenPipeError, ConnectionResetError):
            rescued = None
        print(f"chat model={req.get('model')} think={'off' if new.get('think') is False else 'default'}"
              f"{' (quick ask)' if switch else ''} {seen}{' RESCUED: empty answer, asked again without thinking' if rescued else ''}"
              f" {time.time() - t0:.1f}s", flush=True)

    def _chat(self, req: dict, seen: "Tally") -> bool | None:
        """One /api/chat call. An answer that ends with no text and no tool call (all of it went into the
        thinking, which kagent drops: Hermes then replies with nothing) is asked once more with thinking
        off, when RESCUE_EMPTY is on and the request didn't already have it off. True when that happened."""
        stream = req.get("stream", True) is not False
        rescue = RESCUE and req.get("think") is not False
        opened = self._open(json.dumps(req).encode())
        if not opened:
            return None
        conn, resp = opened
        try:
            if resp.status != 200:
                seen.status = resp.status
                self._relay(resp)
                return False
            if not stream:
                data = resp.read()
                obj = _json(data)
                seen.add(obj)
                if rescue and obj is not None and not answered(obj):
                    again = self._retry(req)
                    if again is not None:
                        status, data2, head = again
                        seen.add(_json(data2), retry=True)
                        self._send_whole(status, head, data2)
                        return True
                self._send_whole(resp.status, resp, data)
                return False
            chunked = self._head(resp, chunked=True)
            held, open_ = [], False
            for line in iter(resp.readline, b""):
                obj = _json(line)
                seen.add(obj)
                if open_:
                    self._write(line, chunked)
                elif obj is not None and answered(obj):
                    open_ = True
                    self._write(b"".join(held) + line, chunked)
                    held = []
                else:
                    held.append(line)
            if not open_ and rescue and seen.lines:
                again = self._retry(req, stream=True)
                if again is not None:
                    for line in again:
                        seen.add(_json(line), retry=True)
                        self._write(line, chunked)
                    self._end(chunked)
                    return True
            self._write(b"".join(held), chunked)
            self._end(chunked)
            return False
        finally:
            conn.close()

    def _send_whole(self, status: int, head, data: bytes):
        self.send_response(status)
        for k, v in (head.getheaders() if hasattr(head, "getheaders") else head):
            if k.lower() not in HOP:
                self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)
        self.wfile.flush()

    def _retry(self, req: dict, stream: bool = False):
        """The same request with thinking off: a list of NDJSON lines when streaming, else (status, body,
        headers). None when Ollama can't be reached or doesn't answer 200 (the first answer stands)."""
        body = json.dumps({**req, "think": False,
                           "options": {**(req.get("options") or {}), **off_options()}}).encode()
        up = urlsplit(UPSTREAM)
        conn = http.client.HTTPConnection(up.hostname, up.port or 80, timeout=900)
        try:
            conn.request("POST", (up.path or "") + self.path, body=body,
                         headers={"Content-Type": "application/json", "Content-Length": str(len(body))})
            resp = conn.getresponse()
            if resp.status != 200:
                resp.read()
                return None
            if stream:
                return list(iter(resp.readline, b""))
            return resp.status, resp.read(), resp.getheaders()
        except OSError as e:
            print(f"retry without thinking failed: {e}", file=sys.stderr, flush=True)
            return None
        finally:
            conn.close()

    do_GET = do_POST = do_PUT = do_DELETE = do_HEAD = do_PATCH = _proxy


def main():
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    srv.daemon_threads = True
    print(f"think-switch on :{PORT} -> {UPSTREAM}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
