"""
🤖 hermes.py — Hermes, the on-call IT agent on your PC, from Telegram  (/hermes)
=================================================================
Hermes runs on the LAN PC (kagent on minikube + Ollama; one agent per model, picked in
/hermes status). It SSHes into
the Pi, runs read-only checks on its own, and asks before it changes anything.
This module talks to it over kagent's A2A API and turns its approval requests into
✅ Allow / ❌ Deny buttons, so no fix runs without your tap.

Unlike /ai (plain chat), Hermes has tools: it looks at containers, mounts, logs,
temperatures, and can propose and run a fix after you approve it.

Commands
  /hermes <problem>     describe a problem; Hermes investigates (keeps the conversation)
  /hermes new           start a fresh conversation
  /hermes status        is Hermes reachable, which model, what Ollama has loaded; buttons
                        switch between the Hermes agents in hermes/manifests (one per model)
  /hermes answer <text> answer a question Hermes asked you
  /hermes jobs          every request is a 🧾 job (hermes_jobs.py): what's running, stop, note, retry.
                        Long jobs keep a live progress box, send a "still on it" notice every few
                        minutes, and are picked up again after a bot restart.
  /hermes stop [#id]    ⏹ stop the running job now (also the box's ⏹ Stop button). The kagent task
                        is canceled and the box says you stopped it.
  /hermes note [#id] <text>   📝 add a note to a job (also 📝 Add note on the box, or reply to the
                        box). Running: Hermes stops its current thinking and starts again in the same
                        conversation with the note. Queued: it goes in with the request. Waiting for
                        your ✅ or answer: that is dropped and Hermes goes on with the note.
  /hermes watch         what the watcher sees right now (load, RAM, heat, disks, crashes)

General questions are fine too (/hermes how do I add a Sonarr indexer?).

🚨 Hermes jumps in by itself (toggle each in /alerts → 🤖 Hermes …):
  hermes_crash    a container crashes, restarts or is OOM-killed (and /diag's stopped containers)
  hermes_storage  a drive or pool disappears, or a disk is almost full
  hermes_load     CPU load, RAM or temperature stays high, or the Pi throttles / under-volts
  hermes_stream   streaming warnings (buffering risk, converting) and VPN problems
  hermes_media    a download was renamed: does it match what Plex / Jellyfin expect?
The bot collects the data on the Pi first; Hermes explains the cause and what it suggests.
  hermes_replace  (on) Hermes's report replaces the plain alert; plain alert if Hermes is unreachable.
A fix still needs your ✅. When the PC is off it stays quiet (the normal alerts still come).

Env
  HERMES_URL        kagent A2A address on the PC, e.g. http://192.168.1.2:8083 (empty = off)
  HERMES_AGENT      namespace/name of the ops agent (default kagent/hermes): the default, and always
                    the one for automatic alerts. /hermes status's buttons pick another one (e.g.
                    kagent/coder) for your messages; the choice is kept in hermes_agent_state.json
  HERMES_OLLAMA_URL Ollama on the PC, for /hermes status (default LOCAL_AI_URL, else HERMES_URL's
                    host on port 11434)
  HERMES_STATUS_URL hermes-status on the PC (minikube, pods, Argo CD) for /hermes status
                    (default HERMES_URL's host on port 8084; off = don't ask)
  HERMES_TIMEOUT    seconds to wait for one turn (default 600)
  HERMES_ALERT_TIMEOUT  same, for automatic alerts before the plain alert goes out (default 180)
  HERMES_JOB_MAX_MIN     a request may run this long in all; after HERMES_TIMEOUT the bot keeps
                         watching the task with GetTask (default 60)
  HERMES_JOB_PING_MIN    "still working" notice on long jobs (default 5, 0 = never)
  HERMES_JOB_RESUME_MIN  after a restart, pick up jobs younger than this (default 120)
  HERMES_WATCH      on (default) | off: the background watcher
  HERMES_WATCH_SECONDS   check interval (default 60)
  HERMES_COOLDOWN_MIN    same problem again after (default 60)
  HERMES_LOAD_FACTOR     load1 above cores × this, 3 checks in a row (default 1.5)
  HERMES_MEM_MIN_PCT     RAM available below this %, 3 checks in a row (default 8)
  HERMES_TEMP_MAX        °C (default 75)
  HERMES_DISK_MAX        % used (default 92)
  HERMES_DISK_PATHS      default /,/storage/shows,/storage/movies,/mnt/HDD

Callback prefix "hm:"
"""
from __future__ import annotations

import asyncio
import contextvars
import html
import json
import os
import re
import secrets
import shutil
import shlex
import socket
import subprocess
import time
import urllib.error
import urllib.request
import uuid

from telegram import ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, TelegramError
from telegram.ext import (ApplicationHandlerStop, CallbackQueryHandler, CommandHandler,
                          ContextTypes, MessageHandler, filters)

import freezeguard
import hermes_jobs as jobs
import hermes_quick

try:
    import alert_log as _alert_log
except Exception:  # noqa: BLE001 — the history is optional, alerts are not
    _alert_log = None


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name, default) or "").strip()


OWNER_ID = int(_env("TELEGRAM_ALLOWED_USER_ID", "0") or "0")
URL = _env("HERMES_URL", "").rstrip("/")
AGENT = _env("HERMES_AGENT", "kagent/hermes").strip("/")
def _ollama_from(url: str) -> str:
    """Ollama on the same PC as Hermes: HERMES_URL's host on port 11434."""
    return re.sub(r"(//[^/:]+)(:\d+)?$", r"\1:11434", url) if url else ""


OLLAMA_URL = (_env("HERMES_OLLAMA_URL") or _env("LOCAL_AI_URL") or _ollama_from(URL)).rstrip("/")
# hermes-status on the PC (hermes/status/hermes-status.py): minikube, pods, agents and Argo CD, for
# /hermes status. Default: HERMES_URL's host on port 8084; "off" = don't ask.
_status_env = _env("HERMES_STATUS_URL", "").rstrip("/")
STATUS_URL = "" if _status_env == "off" else (
    _status_env or (re.sub(r"(//[^/:]+)(:\d+)?$", r"\1:8084", URL) if URL else ""))
_HERE = os.path.dirname(os.path.abspath(__file__))
MANIFESTS = os.path.join(_HERE, "..", "..", "hermes", "manifests")
AGENT_STATE = os.path.join(_HERE, "hermes_agent_state.json")
TIMEOUT = int(_env("HERMES_TIMEOUT", "600") or "600")
ALERT_TIMEOUT = int(_env("HERMES_ALERT_TIMEOUT", "180") or "180")
JOB_MAX = int(_env("HERMES_JOB_MAX_MIN", "60") or "60") * 60      # a request may run this long in all
PING_EVERY = int(_env("HERMES_JOB_PING_MIN", "5") or "5") * 60    # "still working" notice (0 = never)
HEARTBEAT = 12                    # seconds before the progress box shows up, even with no steps yet
RESUME_MAX = int(_env("HERMES_JOB_RESUME_MIN", "120") or "120") * 60   # pick jobs up after a restart
HITL = "https://kagent.dev/extensions/hitl/v1"
# Quick asks ("is jellyfin up?", "what's downloading?") skip the model's thinking step (hermes_quick.py;
# qwen3 reads the mark itself, qwen3.5 through hermes/think-switch):
# on the 8 GB GPU the thinking is most of a reply's time. off = always think.
NO_THINK = _env("HERMES_NO_THINK", "on").lower() != "off"
PENDING_TTL = 30 * 60          # approval buttons expire after 30 minutes
POLL_EVERY = 3

DONE_STATES = {"completed", "failed", "canceled", "rejected"}

WATCH = _env("HERMES_WATCH", "on").lower() != "off"
WATCH_SECONDS = int(_env("HERMES_WATCH_SECONDS", "60") or "60")
COOLDOWN = int(_env("HERMES_COOLDOWN_MIN", "60") or "60") * 60
LOAD_FACTOR = float(_env("HERMES_LOAD_FACTOR", "1.5") or "1.5")
MEM_MIN_PCT = float(_env("HERMES_MEM_MIN_PCT", "8") or "8")
TEMP_MAX = float(_env("HERMES_TEMP_MAX", "75") or "75")
DISK_MAX = float(_env("HERMES_DISK_MAX", "92") or "92")
DISK_PATHS = [p for p in _env("HERMES_DISK_PATHS", "/,/storage/shows,/storage/movies,/mnt/HDD").split(",") if p]
SUBS_FILE = _env("SUBSCRIBERS_FILE", "subscribers.json")
SNOOZE_FILE = _env("SNOOZE_FILE", "snooze.json")
SUSTAIN = 3              # checks in a row before load/RAM/heat counts

# alert types shown in /alerts (gsbot2.ALERT_TYPES has the same keys)
ALERT_KINDS = {
    "hermes_crash":   "💥 crash / restart loop",
    "hermes_storage": "💽 storage problem",
    "hermes_load":    "🔥 load / RAM / heat",
    "hermes_stream":  "🎬 streaming / VPN problem",
    "hermes_media":   "🏷 new download: naming check",
}


class HermesUnavailable(Exception):
    pass


class StreamUnsupported(Exception):
    """kagent refused the streaming call before the turn started: use the blocking one."""


class HermesBusy(HermesUnavailable):
    """kagent didn't take the message (KAGENT_SEND_NOT_ACCEPTED): the session or the agent's runtime
    was still busy or recovering. kagent guarantees nothing was dispatched, so sending again is safe."""

    def __init__(self, msg: str, retry: float):
        super().__init__(msg)
        self.retry = retry


BUSY_WAIT = int(_env("HERMES_BUSY_WAIT", "60") or "60")   # seconds to keep resending a not-accepted message


def _not_accepted(err) -> HermesBusy | None:
    """A JSON-RPC error that kagent marks as retryable (reason KAGENT_SEND_NOT_ACCEPTED)."""
    text = json.dumps(err, default=str) if not isinstance(err, str) else err
    if "KAGENT_SEND_NOT_ACCEPTED" not in text and "input was not accepted" not in text:
        return None
    m = re.search(r'retryAfterMs"?\s*[:=]\s*"?(\d+)', text)
    msg = err.get("message", text) if isinstance(err, dict) else text
    return HermesBusy(str(msg)[:300], max(0.5, int(m.group(1)) / 1000 if m else 0.5))


# =============================================================
# 🔌 A2A JSON-RPC client (kagent 1.0)
# =============================================================
def _endpoint(agent: str | None = None) -> str:
    return f"{URL}/agents/{agent or _agent_now()}"


def _rpc(method: str, params: dict, timeout: float) -> dict:
    body = {"jsonrpc": "2.0", "id": uuid.uuid4().hex, "method": method, "params": params}
    req = urllib.request.Request(
        _endpoint(), data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "A2A-Version": "1.0", "A2A-Extensions": HITL})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            out = json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        raise HermesUnavailable(f"kagent error {e.code}: {e.read().decode(errors='replace')[:300]}")
    except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError) as e:
        raise HermesUnavailable(f"can't reach {URL} ({getattr(e, 'reason', e)}). Is the PC on?")
    if out.get("error"):
        err = out["error"]
        raise _not_accepted(err) or HermesUnavailable(f"{err.get('message', err)}"[:300])
    return out.get("result") or {}


def _state(task: dict) -> str:
    s = str((task.get("status") or {}).get("state", "")).lower()
    return s.replace("task_state_", "").replace("_", "-")


_THINK = re.compile(r"<think>.*?(?:</think>|$)", re.S)


def _no_think(text: str) -> str:
    """Drop the model's private reasoning (qwen3 writes it inside <think>...</think>)."""
    return _THINK.sub("", text or "").replace("</think>", "").strip()


def _texts(parts: list | None) -> str:
    out = []
    for p in parts or []:
        if isinstance(p, dict) and p.get("text"):
            out.append(hermes_quick.unmark(_no_think(p["text"])))
    return "\n".join(t for t in out if t).strip()


def _answer_text(task: dict) -> str:
    """Hermes's reply: the last text part of the turn's artifacts."""
    text = ""
    for a in task.get("artifacts") or []:
        for p in a.get("parts") or []:
            if isinstance(p, dict) and p.get("text") and _no_think(p["text"]):
                text = _no_think(p["text"])
    if not text:
        text = _texts(((task.get("status") or {}).get("message") or {}).get("parts"))
    return text or "(no text in the answer)"


def _tool_calls(task: dict) -> list[str]:
    """Names of tools Hermes called this turn, from the history (best effort)."""
    names, denied = [], set()
    groups = list(task.get("artifacts") or []) + list(task.get("history") or [])
    for m in groups:
        for p in m.get("parts") or []:
            data = p.get("data") if isinstance(p, dict) else None
            if isinstance(data, dict):
                name = data.get("name") or (data.get("function_call") or {}).get("name")
                resp = data.get("response")
                if isinstance(resp, dict) and resp.get("error") and name:
                    denied.add(name)       # a rejected call didn't run, so don't list it
                if name and ("args" in data or "function_call" in data or "response" in data) \
                        and name not in names:
                    names.append(name)
    return [n for n in names if n not in denied]


_KNOWN_TOOLS = ("ssh_run", "restart_container", "ssh_diagnose", "storage_diagnose", "ssh_read_log",
                "list_hosts", "library", "remove_media")


def _text_tool_call(task: dict) -> str | None:
    """The tool name if Hermes's answer is a tool call written out as JSON text (so nothing ran)."""
    text = _answer_text(task)
    if '"arguments"' not in text and '"args"' not in text:
        return None
    for name in _KNOWN_TOOLS:
        if f'"{name}"' in text:
            return name
    if re.search(r'"(?:command|container|check)"\s*:', text):
        return next((n for n in ("ssh_run", "restart_container", "ssh_diagnose")
                     if (n == "ssh_run" and '"command"' in text) or
                     (n == "restart_container" and '"container"' in text and '"command"' not in text) or
                     (n == "ssh_diagnose" and '"check"' in text)), None)
    return None


def _hitl_request(task: dict) -> dict | None:
    meta = (((task.get("status") or {}).get("message") or {}).get("metadata") or {})
    req = meta.get(HITL)
    return req if isinstance(req, dict) else None


def _message(text: str | None, context_id: str | None, task_id: str | None = None,
             hitl: dict | None = None, quick: bool | None = None) -> dict:
    """quick (from quick_ask): True ends the text with qwen3's "/no_think", False with "/think", None
    leaves it as it is."""
    if quick is not None and text:
        text = hermes_quick.mark(text, quick)
    msg = {"messageId": uuid.uuid4().hex, "role": "ROLE_USER", "extensions": [HITL],
           "parts": [{"text": text}] if text else []}
    if context_id:
        msg["contextId"] = context_id
    if task_id:
        msg["taskId"] = task_id
    if hitl:
        msg["metadata"] = {HITL: hitl}
        if not text:
            msg["parts"] = [{"text": "Approved" if any(
                a.get("approved") for a in hitl.get("approvals", [])) else "Denied"}]
    return msg


def _send(msg: dict, timeout: int | None = None) -> dict:
    """The non-streaming call. blocking=false: kagent answers at once with the task (id + state),
    and _run_turn watches it with GetTask, so a long task isn't lost at the socket timeout.
    A server that ignores the flag just blocks until the turn ends or pauses, as before."""
    res = _rpc("SendMessage", {"message": msg, "configuration": {"blocking": False}}, timeout or TIMEOUT)
    return res.get("task") or res


PAUSED_STATES = {"input-required", "auth-required"}


def _wait(task: dict, timeout: int | None = None, emit=None, seen: int | None = None) -> dict:
    """Poll until the turn ends or pauses for a human. emit(kind, payload) gets every history
    message that is new since the first poll (all of them when seen=0), so a task the bot only
    watches (a long one, or one picked up again after a restart) still shows its steps."""
    timeout = timeout or TIMEOUT
    t0 = time.time()
    misses = 0
    while _state(task) not in DONE_STATES | PAUSED_STATES:
        _check_stop()
        if time.time() - t0 > timeout:
            raise HermesUnavailable(f"no answer after {timeout // 60 if timeout >= 120 else timeout}"
                                    f"{' min' if timeout >= 120 else 's'}")
        time.sleep(POLL_EVERY)
        _check_stop()
        try:
            res = _rpc("GetTask", {"id": task.get("id")}, 30)
        except HermesUnavailable:
            misses += 1             # a blip on the LAN: keep waiting, the task runs on the PC
            if misses >= 5:
                raise
            continue
        misses = 0
        task = res.get("task") or res
        if emit is not None:
            hist = task.get("history") or []
            if seen is None:
                seen = len(hist)
            for m in hist[seen:]:
                if isinstance(m, dict):
                    try:
                        emit("message", m)
                    except Exception:  # noqa: BLE001  (progress is cosmetic)
                        pass
            seen = max(seen, len(hist))
    return task


_stream_ok = True      # flips off if kagent won't stream; then turns use the blocking call


def _event_kind(res: dict) -> tuple[str, dict]:
    """One streamed event → (statusUpdate | artifactUpdate | task | message, payload)."""
    for k in ("statusUpdate", "artifactUpdate", "task", "message"):
        if isinstance(res.get(k), dict):
            return k, res[k]
    legacy = {"status-update": "statusUpdate", "artifact-update": "artifactUpdate",
              "task": "task", "message": "message"}
    return legacy.get(str(res.get("kind")), ""), res


def _stream(msg: dict, timeout: int | None, emit) -> dict:
    """Run one turn with SendStreamingMessage and call emit(kind, payload) for every event,
    so Telegram can show what Hermes is doing. Returns the turn's task, like _send."""
    timeout = timeout or TIMEOUT
    body = {"jsonrpc": "2.0", "id": uuid.uuid4().hex, "method": "SendStreamingMessage",
            "params": {"message": msg}}
    req = urllib.request.Request(_endpoint(), data=json.dumps(body).encode(), headers={
        "Content-Type": "application/json", "Accept": "text/event-stream",
        "A2A-Version": "1.0", "A2A-Extensions": HITL})
    t0 = time.time()
    task_id = ctx = None
    arts: list = []
    hist: list = []
    jid = _TURN_JOB.get()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            if jid:
                _streams[jid] = r
            if "event-stream" not in (r.headers.get("Content-Type") or ""):
                out = json.loads(r.read().decode() or "{}")
                if out.get("result"):          # answered in one go: fine too
                    res = out["result"]
                    return res.get("task") or res
                raise StreamUnsupported(str(out.get("error") or out)[:200])
            for raw in r:
                _check_stop()
                if time.time() - t0 > timeout:
                    if task_id:
                        break       # still working: the caller keeps watching it with GetTask
                    raise HermesUnavailable(f"no answer after {timeout}s")
                line = raw.decode(errors="replace").strip()
                if not line.startswith("data:"):
                    continue
                try:
                    ev = json.loads(line[5:].strip())
                except ValueError:
                    continue
                if ev.get("error"):
                    err = ev["error"]
                    if task_id is None and isinstance(err, dict) and err.get("code") == -32601:
                        raise StreamUnsupported(str(err.get("message"))[:200])
                    busy = _not_accepted(err) if task_id is None else None
                    if busy:
                        raise busy
                    raise HermesUnavailable(str(err.get("message", err) if isinstance(err, dict) else err)[:300])
                kind, obj = _event_kind(ev.get("result") or ev)
                task_id = task_id or obj.get("taskId") or (obj.get("id") if kind == "task" else None)
                ctx = ctx or obj.get("contextId")
                if kind == "artifactUpdate" and isinstance(obj.get("artifact"), dict):
                    arts.append(obj["artifact"])
                m = ((obj.get("status") or {}).get("message") if kind == "statusUpdate"
                     else obj if kind == "message" else None)
                if isinstance(m, dict):
                    hist.append(m)
                try:
                    emit(kind, obj)
                except Exception:  # noqa: BLE001  (progress is cosmetic)
                    pass
    except urllib.error.HTTPError as e:
        if e.code in (404, 405, 415, 501):
            raise StreamUnsupported(f"HTTP {e.code}")
        raise HermesUnavailable(f"kagent error {e.code}: {e.read().decode(errors='replace')[:300]}")
    except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError) as e:
        _check_stop()               # ⏹ Stop cuts the stream: that's not the PC being off
        if not task_id:
            raise HermesUnavailable(f"can't reach {URL} ({getattr(e, 'reason', e)}). Is the PC on?")
        # the stream broke mid-turn: carry on by polling the task below
    finally:
        if jid:
            _streams.pop(jid, None)
    _check_stop()
    if not task_id:
        raise HermesUnavailable("Hermes ended the turn without a task")
    try:
        res = _rpc("GetTask", {"id": task_id}, 30)
        task = res.get("task") or res
    except HermesBusy:
        raise
    except HermesUnavailable:
        # a LAN blip right at the hand-off: the task still runs on the PC, so hand back what
        # the stream saw and let _wait (which rides out blips) keep watching it
        task = {"id": task_id, "status": {"state": "working"}}
    if not task.get("artifacts") and arts:
        task["artifacts"] = arts
    task.setdefault("contextId", ctx)
    task["history"] = list(task.get("history") or []) + hist
    return task


def _turn(msg: dict, timeout: int | None, emit) -> dict:
    """One turn. A message kagent didn't accept (session or runtime still busy, e.g. right after
    the PC or WSL started) is sent again with growing pauses for up to BUSY_WAIT seconds."""
    t0, pause = time.time(), 0.0
    while True:
        try:
            return _turn_once(msg, timeout, emit)
        except HermesBusy as e:
            pause = min(max(e.retry, pause * 2 or e.retry), 8.0)
            if time.time() - t0 + pause > BUSY_WAIT:
                raise HermesUnavailable(
                    f"Hermes didn't take the message for {BUSY_WAIT}s (kagent: \"{e}\"). Its runtime is "
                    "still starting or stuck: wait a minute, or on the PC: kubectl -n kagent get pods") from e
            print(f"[hermes] not accepted yet ({e}); sending again in {pause:.1f}s")
            time.sleep(pause)
            _check_stop()


def _turn_once(msg: dict, timeout: int | None, emit) -> dict:
    global _stream_ok
    if _stream_ok:
        try:
            return _stream(msg, timeout, emit)
        except StreamUnsupported as e:
            _stream_ok = False
            print(f"[hermes] streaming not available ({e}); using plain calls")
    task = _send(msg, timeout)
    jid = _TURN_JOB.get()
    if jid in _stops and task.get("id") and _state(task) not in DONE_STATES:
        try:    # a server that ignored blocking=false: the stop came while we waited, cancel it now
            _rpc("CancelTask", {"id": task["id"]}, 15)
        except HermesUnavailable as e:
            print(f"[hermes] CancelTask {task['id']}: {e}")
    _check_stop()
    return task


def is_up(agent: str | None = None) -> bool:
    if not URL:
        return False
    req = urllib.request.Request(f"{_endpoint(agent)}/.well-known/agent-card.json",
                                 headers={"A2A-Version": "1.0"})
    try:
        with urllib.request.urlopen(req, timeout=3) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001
        return False


# =============================================================
# 🔀 Which Hermes: one Agent per model (hermes/manifests), picked in /hermes status
# =============================================================
def _manifest_docs(name: str) -> list[str]:
    try:
        with open(os.path.join(MANIFESTS, name), encoding="utf-8") as f:
            return re.split(r"(?m)^---\s*$", f.read())
    except OSError:
        return []


def _one(doc: str, pattern: str) -> str:
    m = re.search(pattern, doc, re.M)
    return m.group(1).strip().strip("\"'") if m else ""


def _agent_table() -> list[tuple[str, str, int]]:
    """[(namespace/name, model, num_ctx)] for each Hermes Agent in git, which is what Argo CD runs on the
    PC. Agent → AgentTemplate → ModelConfig, read with regexes (the bot has no YAML parser).
    num_ctx is 0 when the ModelConfig doesn't set it. HERMES_AGENT comes first when it isn't one of them."""
    return [(a, m, c) for a, m, c, _ in _agent_rows()]


def _agent_rows() -> list[tuple[str, str, int, str]]:
    """_agent_table's rows plus each ModelConfig's Ollama host ("" when not set)."""
    models, templates, out = {}, {}, []
    for d in _manifest_docs("01-modelconfig.yaml"):
        if _one(d, r"^kind:\s*(\S+)") == "ModelConfig":
            ctx = _one(d, r"^\s+num_ctx:\s*\"?(\d+)")
            models[_one(d, r"^  name:\s*(\S+)")] = (_one(d, r"^  model:\s*(\S+)"), int(ctx) if ctx else 0,
                                                      _one(d, r"^\s+host:\s*(\S+)"))
    for d in _manifest_docs("04-agenttemplate.yaml"):
        if _one(d, r"^kind:\s*(\S+)") == "AgentTemplate":
            templates[_one(d, r"^  name:\s*(\S+)")] = _one(d, r"^  modelConfig:\s*\n\s+name:\s*(\S+)")
    for d in _manifest_docs("05-agent.yaml"):
        if _one(d, r"^kind:\s*(\S+)") == "Agent":
            ns = _one(d, r"^  namespace:\s*(\S+)") or "kagent"
            ref = _one(d, r"^    ref:\s*\n\s+name:\s*(\S+)")
            name = _one(d, r"^  name:\s*(\S+)")
            model, ctx, host = models.get(templates.get(ref, ""), ("", 0, ""))
            out.append((f"{ns}/{name}", model or "?", ctx, host))
    if all(a != AGENT for a, _, _, _ in out):
        out.insert(0, (AGENT, "?", 0, ""))
    return out


def agents() -> list[tuple[str, str]]:
    """[(namespace/name, model)] for each Hermes Agent in git (see _agent_table)."""
    return [(a, m) for a, m, _ in _agent_table()]


def _usage_total(task: dict) -> int:
    """The most tokens one model call of this turn used (prompt + output), from kagent's
    kagent.dev/a2a/usage metadata on the turn's artifacts and status message; 0 if absent."""
    best = 0
    holders = list(task.get("artifacts") or []) + [((task.get("status") or {}).get("message") or {})]
    for h in holders:
        u = ((h or {}).get("metadata") or {}).get("kagent.dev/a2a/usage")
        if isinstance(u, dict):
            try:
                best = max(best, int(u.get("totalTokenCount") or 0))
            except (TypeError, ValueError):
                pass
    return best


def _full_note(task: dict, agent: str | None = None) -> str:
    """When a reply used the agent's whole context window (num_ctx), say so: the model ran out of room,
    which comes back as an empty or cut-off answer. "" otherwise."""
    agent = agent or _agent_now()
    limit = next((c for a, _, c in _agent_table() if a == agent), 0)
    used = _usage_total(task)
    if not limit or used < limit - 64:
        return ""
    return (f"⚠️ This conversation is full ({used:,} of {limit:,} tokens), so the answer was cut. "
            "Your next message starts a fresh one (or send /hermes new).")


# Handover: when the chat's conversation passes HANDOVER_AT of the model's window, Hermes writes a short
# note for himself in the old conversation (there's still room), the bot starts a fresh one, and the
# note goes in front of your next message there. You keep talking as if nothing happened.
HANDOVER_AT = float(_env("HERMES_HANDOVER_AT", "0.85") or "0.85")     # 0 = off
HANDOVER_TIMEOUT = 180
HANDOVER_PROMPT = (
    "[Automatic message from the bot, not from the owner] This conversation is almost out of room and will "
    "continue in a fresh one where you won't see any of this. Write a handover note for yourself. "
    "Do not call any tools. Cover: what the owner asked for, what you checked and found (with the key "
    "evidence), what you changed or fixed, what is still open or waiting for him, and anything he asked "
    "you to keep in mind. Plain short lines, at most 200 words. Reply with the note only.")
HANDOVER_FALLBACK = ("(Your previous conversation with the owner ran out of room before a handover note could "
                     "be written. If you need something from it, ask him.)")


def _with_handover(msg: dict | None, chat_data: dict) -> dict | None:
    """The first message of a fresh conversation carries the pending handover note, once."""
    if not msg or msg.get("contextId") or msg.get("taskId") or not chat_data.get("hermes_handover"):
        return msg
    parts = msg.get("parts") or []
    if not parts or not isinstance(parts[0], dict) or not parts[0].get("text"):
        return msg
    note = chat_data.pop("hermes_handover")
    parts[0] = {**parts[0], "text": ("HANDOVER from your previous conversation with the owner (it ran out of room):\n"
                                     f"{note}\n\nIdan's new message:\n{parts[0]['text']}")}
    return msg


async def _nudge(task: dict, prompt: str | None = None, answer: str | None = None) -> tuple[dict, str]:
    """Ask once more in the same conversation: for the write-up (empty answer) or to carry on (it only
    announced its next step). (task, answer) of the follow-up once it completed; else the given ones."""
    prompt, answer = prompt or NUDGE_PROMPT, answer or EMPTY
    timeout = HANDOVER_TIMEOUT if prompt == NUDGE_PROMPT else TIMEOUT
    try:
        t = await asyncio.to_thread(_turn, _message(prompt, task["contextId"]), timeout, lambda *_: None)
        if _state(t) not in DONE_STATES | PAUSED_STATES and t.get("id"):
            t = await asyncio.to_thread(_wait, t, timeout)
        if _state(t) == "completed":
            return t, _answer_text(t)
    except Exception as e:  # noqa: BLE001 — the first answer is still reported
        print(f"[hermes] follow-up turn failed: {e}")
    return task, answer


async def _handover(bot, chat_id: int, chat_data: dict, task: dict, used: int, full: bool) -> None:
    """Start a fresh conversation when this one is (nearly) full, with a note from Hermes to himself."""
    limit = next((c for a, _, c in _agent_table() if a == _agent_now()), 0)
    ctx = task.get("contextId")
    if not HANDOVER_AT or not limit or not ctx or (not full and used < limit * HANDOVER_AT):
        return
    note = ""
    if not full:                                  # a full one has no room left to write the note
        try:
            t = await asyncio.to_thread(_turn, _message(HANDOVER_PROMPT, ctx), HANDOVER_TIMEOUT,
                                        lambda *_: None)
            if _state(t) not in DONE_STATES | PAUSED_STATES and t.get("id"):
                t = await asyncio.to_thread(_wait, t, HANDOVER_TIMEOUT)
            if _state(t) == "completed" and not _full_note(t):
                note = _answer_text(t)
        except Exception as e:  # noqa: BLE001 — the fresh start still happens, without a note
            print(f"[hermes] handover note failed: {e}")
        if note == "(no text in the answer)":
            note = ""
    new_conversation(chat_data)
    chat_data["hermes_handover"] = note[:3000] or HANDOVER_FALLBACK
    pct = round(100 * used / limit)
    await _say(bot, chat_id, f"🔄 {_who()}: conversation {pct}% full, continuing in a fresh one",
               "Hermes wrote a handover note, so just keep going." if note else
               "No handover note this time: if Hermes needs something from before, tell him again.")


_chosen: dict[str, str | None] = {"agent": None}   # cache of hermes_agent_state.json


def current_agent() -> str:
    """The Hermes that gets messages: the one picked in /hermes status, else HERMES_AGENT."""
    a = _chosen["agent"]
    if a is None:
        try:
            with open(AGENT_STATE, encoding="utf-8") as f:
                a = str((json.load(f) or {}).get("agent") or "")
        except (OSError, ValueError, AttributeError):
            a = ""
        if a and all(a != x for x, _ in agents()):
            a = ""                                     # removed from git since: back to the default
        _chosen["agent"] = a
    return a or AGENT


# The agent of the turn being run: _run sets it, so every call of that turn (and its threads) goes to
# the same agent. Records of a turn (approval buttons, questions, replies) keep it too, so answering
# them later reaches the agent that asked, whichever one /hermes status points at by then.
_TURN_AGENT: contextvars.ContextVar[str] = contextvars.ContextVar("hermes_turn_agent", default="")
_TURN_JOB: contextvars.ContextVar[str] = contextvars.ContextVar("hermes_turn_job", default="")   # 🧾 job id

# ⏹ Stop and 📝 note: how a running job is told to stop. The worker thread (_wait, _stream, _turn)
# reads _stops for its own job (asyncio.to_thread copies _TURN_JOB) and raises Interrupted.
_stops: dict[str, str] = {}          # job → "cancel" (⏹ Stop) | "note" (stop, then go on with the note)
_notes: dict[str, list[str]] = {}    # job → notes Hermes hasn't been given yet
_streams: dict[str, object] = {}     # job → its open streaming response, so a stop doesn't wait for an event


class Interrupted(Exception):
    """The owner stopped this turn: args[0] is "cancel" or "note"."""


def _check_stop() -> None:
    jid = _TURN_JOB.get()
    if jid and jid in _stops:
        raise Interrupted(_stops[jid])


def _cut_stream(jid: str) -> None:
    """Wake the worker thread that is blocked reading this job's event stream."""
    r = _streams.get(jid)
    if r is None:
        return
    try:
        r.fp.raw._sock.shutdown(socket.SHUT_RDWR)   # http.client response → its socket
    except Exception:  # noqa: BLE001
        try:
            r.close()
        except Exception:  # noqa: BLE001
            pass


def _agent_now() -> str:
    return _TURN_AGENT.get() or current_agent()


def _has_switch(agent: str) -> bool:
    """Whether a "/no_think" mark reaches this agent's model as a switch: qwen3 reads it itself; any model
    behind think-switch (hermes/think-switch, its ModelConfig host) gets it as Ollama's "think": false.
    The Coder talks to Ollama directly on qwen3.5, which would only see the mark as text."""
    for a, model, _, host in _agent_rows():
        if a == agent:
            return model.lower().startswith("qwen3:") or "think-switch" in host
    return False


def quick_ask(text: str | None, agent: str | None = None) -> bool | None:
    """Which thinking switch an ask of the owner's gets (for _message's quick): True = "/no_think" for a quick
    route (hermes_quick.py), False = "/think" for any other, so a "/no_think" earlier in the
    conversation doesn't carry over. None (no switch) when HERMES_NO_THINK=off or the agent's model
    can't take one (_has_switch: the Coder's qwen3.5 straight to Ollama)."""
    if not NO_THINK:
        return None
    if not _has_switch(agent or _agent_now()):
        return None
    return hermes_quick.is_quick(text)


def _who(agent: str | None = None) -> str:
    """How the bot names an agent in Telegram: "Coder" for the coder agent, else "Hermes"."""
    return "Coder" if (agent or _agent_now()).split("/")[-1].startswith("coder") else "Hermes"


def set_agent(agent: str) -> None:
    _chosen["agent"] = agent
    tmp = AGENT_STATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"agent": agent}, f)
    os.replace(tmp, AGENT_STATE)


def ollama_loaded() -> list[str] | None:
    """What Ollama on the PC has in memory now, e.g. ["qwen3:8b (6.3 GB, 100% on GPU)"]; None = no answer."""
    if not OLLAMA_URL:
        return None
    try:
        with urllib.request.urlopen(f"{OLLAMA_URL}/api/ps", timeout=3) as r:
            models = json.loads(r.read().decode() or "{}").get("models") or []
    except Exception:  # noqa: BLE001
        return None
    out = []
    for m in models:
        size, vram = m.get("size") or 0, m.get("size_vram") or 0
        gpu = f", {round(100 * vram / size)}% on GPU" if size else ""
        out.append(f"{m.get('name', '?')} ({size / 1e9:.1f} GB{gpu})")
    return out


_CONVERSATION_KEYS = ("hermes_ctx", "hermes_ask", "hermes_used", "hermes_used_agent")


def new_conversation(chat_data: dict) -> None:
    """/hermes new and the chat bar's 🆕: the next message starts a fresh conversation."""
    for k in _CONVERSATION_KEYS:
        chat_data.pop(k, None)


def _forget_conversations(app) -> None:
    """After a switch, the chats' running conversation belongs to the other agent: the next message
    starts a new one. Open buttons, questions and replies to old messages keep working: each one
    remembers its own agent."""
    for chat_data in (getattr(app, "chat_data", None) or {}).values():
        new_conversation(chat_data)


def busy() -> bool:
    """Is any Hermes turn running or waiting in line, in any chat?"""
    return any(_chat_busy(c) for c in set(_queues) | _running)


def switch_agent(app, index: int) -> tuple[bool, str]:
    """From now on, send the owner's messages to agents()[index]. (switched, text for the button)."""
    ags = agents()
    if not 0 <= index < len(ags):
        return False, "This button is out of date. Use /hermes status again."
    agent, model = ags[index]
    if agent == current_agent():
        return False, f"Already using {_who(agent)} · {model}"
    if busy():
        return False, f"{_who()} is still answering. Switch when it's done."
    set_agent(agent)
    _forget_conversations(app)
    return True, f"Switched to {_who(agent)} · {model}"


def bar_info(chat_data: dict | None) -> dict:
    """What Hermes chat's pinned bar shows (ai_mode): the agent in use and its model, how full this
    chat's conversation is (tokens of the last reply, 0 = new conversation) out of the model's num_ctx,
    who gets automatic alerts, and the other agents to switch to (index into agents())."""
    cur, table = current_agent(), _agent_table()
    model, limit = next(((m, c) for a, m, c in table if a == cur), ("?", 0))
    cd = chat_data or {}
    used = cd.get("hermes_used") if cd.get("hermes_ctx") and cd.get("hermes_used_agent") == cur else 0
    return {"who": _who(cur), "model": model, "used": int(used or 0), "limit": limit, "alerts": _who(AGENT),
            "others": [(i, _who(a), m) for i, (a, m, _) in enumerate(table) if a != cur]}


# =============================================================
# 💬 Conversations: the owner's recent ones, to resume or drop from the list (/hermes chats)
# =============================================================
CONVOS_STATE = os.path.join(_HERE, "hermes_convos_state.json")   # git-ignored (*_state.json)
CONVOS_MAX = 30          # kept in the file
CONVOS_SHOWN = 8         # listed in Telegram
CONVOS_DAYS = float(_env("HERMES_CHATS_KEEP_DAYS", "7") or "7")   # older ones drop off (0 = keep)


def _convos_load() -> list[dict]:
    try:
        with open(CONVOS_STATE, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    cutoff = time.time() - CONVOS_DAYS * 86400 if CONVOS_DAYS > 0 else 0
    return [c for c in data if isinstance(c, dict) and c.get("ctx") and c.get("agent")
            and (c.get("last") or c.get("started") or 0) >= cutoff]


def _convos_save(convos: list[dict]) -> None:
    tmp = CONVOS_STATE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(convos[:CONVOS_MAX], f, ensure_ascii=False)
        os.replace(tmp, CONVOS_STATE)
    except OSError as e:
        print(f"[hermes] can't write {CONVOS_STATE}: {e}")


def _first_user_text(task: dict) -> str:
    """The first thing the owner wrote in this task (kagent keeps the turn's messages in history), as a title."""
    for m in task.get("history") or []:
        if str(m.get("role", "")).lower() not in ("role_user", "user"):
            continue
        text = _texts(m.get("parts"))
        if "\n\nIdan's new message:\n" in text:      # a handover's fresh conversation: his message
            text = text.rsplit("\n\nIdan's new message:\n", 1)[1]
        if "His reply: " in text:                    # a reply to an older message: the reply itself
            text = text.rsplit("His reply: ", 1)[1]
        text = " ".join(text.split())
        if text:
            return text[:60] + ("…" if len(text) > 60 else "")
    return ""


def note_conversation(task: dict, agent: str, used: int) -> None:
    """After a turn of the owner's own conversation: remember it (newest first) for /hermes chats."""
    ctx = task.get("contextId")
    if not ctx:
        return
    convos = _convos_load()
    old = next((c for c in convos if c["ctx"] == ctx), None)
    entry = old or {"ctx": ctx, "agent": agent, "title": "", "started": time.time()}
    if not entry.get("title"):
        entry["title"] = _first_user_text(task) or "(untitled)"
    entry.update(agent=agent, last=time.time(), used=int(used or 0))
    _convos_save([entry] + [c for c in convos if c["ctx"] != ctx])


def _ago(ts: float | None) -> str:
    s = max(0, time.time() - (ts or 0))
    if s < 3600:
        return f"{max(1, round(s / 60))} min ago"
    if s < 86400:
        return f"{round(s / 3600)} h ago"
    return f"{round(s / 86400)} d ago"


def conversations_view(chat_data: dict | None):
    """/hermes chats and the bar's 💬: the recent conversations, the open one marked 👉."""
    convos = _convos_load()[:CONVOS_SHOWN]
    table = {a: (m, c) for a, m, c in _agent_table()}
    cur_ctx = (chat_data or {}).get("hermes_ctx")
    if not convos:
        return ("💬 No saved conversations yet. They show up here after the first answer.",
                InlineKeyboardMarkup([[InlineKeyboardButton("🆕 New", callback_data="am:n")]]))
    lines, rows = ["💬 Recent conversations (newest first)"], []
    for c in convos:
        model, limit = table.get(c["agent"], ("gone from git", 0))
        pct = f" · {min(100, round(100 * c.get('used', 0) / limit))}% full" if limit and c.get("used") else ""
        mark = "👉" if c["ctx"] == cur_ctx else "▫️"
        lines.append(f"{mark} {c['title']}\n     {_who(c['agent'])} · {model} · {_ago(c.get('last'))}{pct}")
        key = c["ctx"][:12]
        rows.append([InlineKeyboardButton(f"▶️ {c['title'][:30]}", callback_data=f"hm:v:r{key}"),
                     InlineKeyboardButton("🗑", callback_data=f"hm:v:d{key}")])
    rows.append([InlineKeyboardButton("🆕 New", callback_data="am:n")])
    lines.append("▶️ continues one (switching agent if needed), 🗑 drops it from this list "
                 "(kagent's copy on the Pi stays).")
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def resume_conversation(app, chat_data: dict, key: str) -> tuple[bool, str]:
    """Continue a listed conversation in this chat. Switches to its agent first if needed."""
    c = next((c for c in _convos_load() if c["ctx"].startswith(key)), None) if key else None
    if not c:
        return False, "That conversation isn't in the list anymore."
    names = [a for a, _ in agents()]
    if c["agent"] not in names:
        return False, f"Its agent ({c['agent']}) isn't in hermes/manifests anymore."
    if c["agent"] != current_agent():
        ok, note = switch_agent(app, names.index(c["agent"]))
        if not ok:
            return False, note
    chat_data.update(hermes_ctx=c["ctx"], hermes_used=c.get("used", 0), hermes_used_agent=c["agent"])
    chat_data.pop("hermes_ask", None)
    return True, f"Continuing: {c['title'][:60]}"


def remove_conversation(key: str) -> bool:
    convos = _convos_load()
    keep = [c for c in convos if not (key and c["ctx"].startswith(key))]
    if len(keep) == len(convos):
        return False
    _convos_save(keep)
    return True


def cluster_status() -> dict | None:
    """hermes-status's JSON from the PC; None = no answer (PC off, service down, or not installed)."""
    if not STATUS_URL:
        return None
    try:
        with urllib.request.urlopen(f"{STATUS_URL}/status", timeout=6) as r:
            data = json.loads(r.read().decode() or "{}")
        return data if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001
        return None


def _pi_head() -> str:
    """The commit the Pi's checkout is on (auto-deploy keeps it at main), short; "" if unknown."""
    try:
        out = subprocess.run(["git", "-C", _HERE, "rev-parse", "--short=7", "HEAD"],
                             capture_output=True, text=True, timeout=5)
        return out.stdout.strip() if out.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _cluster_lines(st: dict | None, head: str = "") -> tuple[bool, list[str]]:
    """(all good, lines) for the cluster part of /hermes status."""
    if st is None:
        return False, ["☸️ Cluster: no answer from hermes-status on the PC "
                       "(PC off, or not installed yet: re-run the Hermes installer)"]
    cl = st.get("cluster") or {}
    if not cl.get("ok"):
        return False, [f"☸️ minikube: ❌ not answering ({str(cl.get('error') or '?')[:120]})"]
    good = True
    nodes = st.get("nodes") or []
    nodes_ok = bool(nodes) and all(n.get("ready") for n in nodes)
    good &= nodes_ok
    lines = [f"☸️ minikube: {'✅ up' if nodes_ok else '⚠️ node not ready'}"]
    ags = st.get("agents") or []
    if ags:
        good &= all(a.get("ready") for a in ags)
        lines.append("🧩 Agents: " + " · ".join(
            f"{a.get('name')} {'✅ Ready' if a.get('ready') else '⏳ ' + (a.get('reason') or 'not ready')}"
            for a in ags))
    elif st.get("agents_error"):
        good = False
        lines.append(f"🧩 Agents: ❓ {str(st['agents_error'])[:100]}")
    pods, bad = st.get("pods") or {}, []
    parts = []
    for ns, p in pods.items():
        if p.get("error"):
            parts.append(f"{ns} ❓")
            good = False
            continue
        ok = p.get("ready") == p.get("total")
        good &= ok
        parts.append(f"{ns} {p.get('ready')}/{p.get('total')}{'' if ok else ' ⚠️'}")
        bad += [f"   ⚠️ {ns}/{b}" for b in p.get("bad") or []]
    if parts:
        lines.append("📦 Pods ready: " + " · ".join(parts))
        lines += bad[:5]
    argo = st.get("argocd") or {}
    if argo.get("error"):
        good = False
        lines.append(f"🐙 Argo CD: ❓ {str(argo['error'])[:100]}")
    elif argo:
        sync, health = argo.get("sync", "?"), argo.get("health", "?")
        ok = sync == "Synced" and health == "Healthy"
        good &= ok
        rev = argo.get("revision") or ""
        line = f"🐙 Argo CD ({argo.get('app')}): {'✅' if ok else '⚠️'} {sync} · {health}" + (f" · {rev}" if rev else "")
        if rev and head and not head.startswith(rev[:7]) and not rev.startswith(head):
            line += f" (the Pi is on {head})"
        lines.append(line)
        if argo.get("phase") and argo["phase"] != "Succeeded":
            lines.append(f"   last sync: {argo['phase']}" + (f": {argo['message']}" if argo.get("message") else ""))
    return good, lines


# Hermes down → wake it: /pc's buttons (handled by pcpower.py, which asks before doing anything)
WAKE_ROW = [InlineKeyboardButton("▶️ Wake Hermes (start WSL)", callback_data="pc:ask:wslon"),
            InlineKeyboardButton("💻 PC status", callback_data="pc:st")]


def _status_view(ags: list[tuple[str, str]], up: list[bool], loaded: list[str] | None,
                 cluster: dict | None | bool = False, head: str = "", backup: str = ""):
    """/hermes status: each agent with its model, which one gets your messages, and Ollama's memory.
    cluster: hermes-status's JSON (None = no answer, False = not asked) for minikube / pods / Argo CD.
    backup: backup_check.status_line(), the backup model's last daily check ("" = leave it out)."""
    cur = current_agent()
    lines = []
    if cluster is not False:
        good, cl = _cluster_lines(cluster, head)
        verdict = ("✅ Hermes is up: cluster, agents and Argo CD all healthy" if good and all(up)
                   else "⚠️ Hermes is not fully up: see below")
        lines += [verdict, ""] + cl + [""]
    lines.append(f"🤖 Agents at {URL}")
    for (a, model), ok in zip(ags, up):
        lines.append(f"{'👉' if a == cur else '▫️'} {_who(a)} ({a.split('/')[-1]}) · {model} · "
                     f"{'✅ reachable' if ok else '❌ not reachable'}")
    lines.append(f"Automatic alerts always go to {AGENT.split('/')[-1]}.")
    if not any(up):
        lines.append("(PC off, minikube stopped, or port-forward down)")
    if loaded is None:
        lines.append("🧠 Ollama on the PC: no answer")
    else:
        lines.append("🧠 Ollama on the PC now: " + (", ".join(loaded) or "nothing loaded (loads with the next message)"))
    if backup:
        lines.append(backup)
    rows = []
    if len(ags) > 1:
        rows.append([
            InlineKeyboardButton(("✅ " if a == cur else "") + f"{_who(a)} · {m}", callback_data=f"hm:m:{i}")
            for i, (a, m) in enumerate(ags)])
        lines.append("Tap one to send your messages to it (starts a new conversation).")
    if not any(up):
        rows.append(WAKE_ROW)
    return "\n".join(lines), (InlineKeyboardMarkup(rows) if rows else None)


async def _status_now():
    ags = agents()
    up, loaded, cluster, head = await asyncio.gather(
        asyncio.gather(*(asyncio.to_thread(is_up, a) for a, _ in ags)),
        asyncio.to_thread(ollama_loaded), asyncio.to_thread(cluster_status), asyncio.to_thread(_pi_head))
    try:      # /alerts lists the backup check with /hermes status as where to see it
        import backup_check
        backup = backup_check.status_line()
    except Exception as e:  # noqa: BLE001 — the status matters more than this line
        print(f"[HERMES] backup check line: {type(e).__name__}: {e}")
        backup = ""
    return _status_view(ags, list(up), loaded, cluster if STATUS_URL else False, head, backup)


# =============================================================
# 🎛 Telegram side
# =============================================================
def _is_owner(update: Update) -> bool:
    u = update.effective_user
    return bool(OWNER_ID) and u is not None and u.id == OWNER_ID


async def _typing(bot, chat_id: int, done: asyncio.Event) -> None:
    while not done.is_set():
        try:
            await bot.send_chat_action(chat_id, "typing")
        except TelegramError:
            pass
        try:
            await asyncio.wait_for(done.wait(), timeout=4)
        except asyncio.TimeoutError:
            pass


async def _say(bot, chat_id: int, head: str, body: str = "", markup=None, foot: str = ""):
    text = f"<b>{html.escape(head)}</b>"
    if body:
        tag = "blockquote expandable" if len(body) > 700 else "blockquote"
        text += f"\n<{tag}>{html.escape(body[:CARD_MAX])}</blockquote>"
    if foot:
        text += f"\n<i>{html.escape(foot)}</i>"
    try:
        return await bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=markup)
    except TelegramError:
        return await bot.send_message(chat_id, f"{head}\n{body[:CARD_MAX]}\n{foot}".strip(), reply_markup=markup)


REPLY_HINT = "↩️ Reply to this message to answer {who} or give it the next step."
_REPLY_HINTS = tuple(REPLY_HINT.format(who=w) for w in ("Hermes", "Coder"))   # every wording, to recognize it


def _remember(app, m, ctx: str | None, ask: str | None = None) -> None:
    """Map a Hermes message to its conversation, so replying to it continues that conversation."""
    mid = m if isinstance(m, int) else getattr(m, "message_id", None)
    if not mid or not ctx:
        return
    msgs = app.bot_data.setdefault("hermes_msgs", {})
    msgs[mid] = {"ctx": ctx, "ask": ask, "agent": _agent_now()}
    for k in list(msgs)[:-300]:
        msgs.pop(k, None)


_HIDDEN_TOOLS = {"adk_request_confirmation"}


def _step_label(name: str, args) -> str:
    a = args if isinstance(args, dict) else {}
    if name == "ssh_diagnose":
        extra = a.get("container") or a.get("service") or a.get("path") or ""
        return f"checking {a.get('check', '?')}" + (f" ({extra})" if extra else "")
    if name == "ssh_read_log":
        return f"reading {a.get('path', 'a log')}"
    if name in ("ssh_run", "ssh_confirm"):
        return f"running: {str(a.get('command', ''))[:80]}"
    if name in ("web_read", "http_request", "web_confirm", "browser_navigate"):
        return f"opening {str(a.get('url', '?'))[:80]}"
    if name == "http_send":
        return f"sending {str(a.get('method', '?'))[:7]} to {str(a.get('url', '?'))[:80]}"
    if name == "restart_container":
        return f"restarting {a.get('container', '?')}"
    if name == "storage_diagnose":
        return f"checking storage: {a.get('check', '?')}" + (f" ({a['path']})" if a.get("path") else "")
    if name == "library":
        return f"checking the library: {a.get('check', '?')}" + (f" ({a['name']})" if a.get("name") else "")
    if name == "remove_media":
        return f"removing {os.path.basename(str(a.get('path', '?')))}"
    if name == "restore_media":
        return f"restoring {a.get('name', '?')}"
    if name == "list_hosts":
        return "looking up the servers"
    if name == "ask_user":
        return "asking you"
    if name == "code_files":
        return "listing the bot's files"
    if name == "code_search":
        return f"searching the code for {str(a.get('pattern', '?'))[:40]}"
    if name == "code_read":
        return f"reading {os.path.basename(str(a.get('path', '?')))}" + (f" from line {a['start']}" if a.get("start") else "")
    if name == "stage_edit":
        return f"editing {os.path.basename(str(a.get('path', '?')))}"
    if name == "show_change":
        return "showing the change"
    if name == "discard_change":
        return "discarding the change"
    if name == "open_pr":
        return "opening a pull request"
    return name


def _job_kb(jid: str | None):
    """⏹ Stop and 📝 Note on a job's card while it is queued or running."""
    if not jid:
        return None
    return InlineKeyboardMarkup([[InlineKeyboardButton("⏹ Stop", callback_data=f"hm:j:x{jid}"),
                                  InlineKeyboardButton("📝 Add note", callback_data=f"hm:j:n{jid}")]])


def _done_kb(label: str) -> InlineKeyboardMarkup:
    """A pressed button's message keeps one inert button that says what was chosen, instead of
    the bot posting "👉 Yes" / "✅ Allowed" as a new message."""
    return InlineKeyboardMarkup([[InlineKeyboardButton(label[:60], callback_data="hm:z:")]])


def _seed_steps(saved) -> list[list]:
    """The steps a job's earlier turns saved ("✅ checking disk"), so its card keeps the whole job
    across approvals, answers and notes. A step still ⏳ when its turn ended has finished since."""
    out = []
    for s in saved or []:
        mark, _, label = str(s).partition(" ")
        if label:
            out.append([None, label, "✅" if mark == "⏳" else mark])
    return out


async def _card_set(bot, chat_id: int, jid: str | None, text: str, kb=None) -> bool:
    """Edit a job's card (its progress message) outside a running turn: queued, stopped. False if
    the job has no card or Telegram refused the edit."""
    j = jobs.get(jid) if jid else None
    mid = (j or {}).get("progress_msg")
    if not mid:
        return False
    try:
        await bot.edit_message_text(text, chat_id=chat_id, message_id=mid, parse_mode="HTML",
                                    reply_markup=kb)
        return True
    except TelegramError:
        return False


class _Progress:
    """The job's card: one Telegram message that shows what Hermes is doing right now, edited as
    it goes. Your request's "looking into it" reply is the card from the start (its id is in the
    job file), and every turn of the same job (after ✅ Allow, an answer, Yes or a note) edits that
    same message instead of posting a new box. Without a card (alerts) a box shows up after
    HEARTBEAT seconds even when Hermes only thinks, and becomes the card. When a turn ends the
    card folds into one line with its steps in a collapsed quote. On long jobs a short "still
    working" notice comes every PING_EVERY seconds (the edits are silent; the notice makes your
    phone buzz; only the newest one is kept). Steps and the kagent task id go to the job file, so
    /hermes jobs and a restarted bot know where the job is."""

    TICK = 10                          # seconds between clock-only edits

    def __init__(self, bot, chat_id: int, job: str | None = None, t0: float | None = None):
        self.bot, self.chat_id = bot, chat_id
        self.who = _who()                  # made inside _run, so this is the turn's agent
        self.job = job
        self.msg = None
        rec = (jobs.get(job) or {}) if job else {}
        self.card: int | None = rec.get("progress_msg") if isinstance(rec.get("progress_msg"), int) else None
        self.steps: list[list] = _seed_steps(rec.get("steps"))   # [call id, label, mark]
        self.note = ""
        self.t0 = t0 or time.time()
        self.dirty = False
        self.shown = 0.0                   # when the box was last edited
        self.task_id: str | None = None
        self.ctx: str | None = None
        self.saved_task = False
        self.pinged = 0                    # "still working" notices sent
        self.ping_msg = None
        self.stopped = ""                  # "cancel" / "note": you stopped it (shown in the box)

    def _kb(self, final: bool):
        """⏹ Stop and 📝 Note on the box while the job runs; gone when it ends."""
        return None if final else _job_kb(self.job)

    @property
    def card_id(self) -> int | None:
        return getattr(self.msg, "message_id", None) if self.msg is not None else self.card

    def _has_box(self) -> bool:
        return self.msg is not None or bool(self.card)

    def on_event(self, kind: str, obj: dict) -> None:
        if isinstance(obj, dict):
            self.task_id = self.task_id or obj.get("taskId") or (obj.get("id") if kind == "task" else None)
            self.ctx = self.ctx or obj.get("contextId")
        if kind == "statusUpdate":
            parts = (((obj.get("status") or {}).get("message")) or {}).get("parts") or []
        elif kind == "artifactUpdate":
            parts = (obj.get("artifact") or {}).get("parts") or []
        elif kind == "message":
            parts = obj.get("parts") or []
        else:
            return
        for p in parts:
            if not isinstance(p, dict):
                continue
            d = p.get("data")
            if isinstance(d, dict) and d.get("name") and d["name"] not in _HIDDEN_TOOLS:
                if "response" in d:
                    resp = d.get("response")
                    bad = isinstance(resp, dict) and bool(resp.get("error"))
                    waiting = bad and "confirm" in str(resp.get("error")).lower()   # waiting for Allow
                    for st in reversed(self.steps):
                        if st[2] == "⏳" and (st[0] == d.get("id") or not d.get("id")):
                            st[2] = "⏸" if waiting else "⚠️" if bad else "✅"
                            break
                elif "args" in d:
                    self.steps.append([d.get("id"), _step_label(d["name"], d.get("args")), "⏳"])
                self.dirty = True
            elif p.get("text") and kind == "statusUpdate":
                t = " ".join(_no_think(str(p["text"])).split())
                if len(t) > 30:
                    self.note = t[:240]
                    self.dirty = True

    def _render(self, final: bool, paused: bool = False) -> str:
        secs = time.time() - self.t0
        took = jobs.ago(self.t0)
        tag = f" · #{self.job}" if self.job else ""
        head = f"🤖 {self.who} worked {took}{tag}" if final else f"🤖 {self.who} is working… {took}{tag}"
        if final and paused:
            head = f"✋ {self.who} is waiting for you · {took}{tag}"
        if final and self.stopped == "cancel":
            head = f"⏹ You stopped {self.who} after {took}{tag}"
        elif final and self.stopped == "note":
            head = f"📝 {self.who} stopped after {took}{tag} to take your note"
        steps = self.steps[-12:]
        rows = [f"… {len(self.steps) - 12} earlier steps"] if len(self.steps) > 12 else []
        for _, label, mark in steps:
            rows.append(f"{('⏸' if paused else '✅') if final and mark == '⏳' else mark} {html.escape(label)}")
        if final:
            # folded: one line in the chat, the steps one tap away
            n = len(self.steps)
            line = f"<b>{html.escape(head)}</b>" + (f" · {n} step{'s' if n != 1 else ''}" if n else "")
            return line + (f"\n<blockquote expandable>{chr(10).join(rows)}</blockquote>" if rows else "")
        lines = [f"<b>{html.escape(head)}</b>"] + rows
        if not final:
            if self.note:
                lines.append(f"💭 <i>{html.escape(self.note)}</i>")
            elif not self.steps:
                lines.append("💭 <i>thinking…</i>")
            if secs > 90:
                lines.append("<i>You'll get a message when it's done. /hermes jobs shows all jobs.</i>")
            if self.job:
                lines.append("<i>↩️ Reply to this box to add a note; Hermes restarts with it.</i>")
        return "\n".join(lines)

    def _save(self) -> None:
        if not self.job:
            return
        fields = {"steps": [f"{m} {lb}" for _, lb, m in self.steps[-30:]]}
        if self.card_id:
            fields["progress_msg"] = self.card_id
        if self.task_id and not self.saved_task:
            fields["task_id"], self.saved_task = self.task_id, True
        if self.ctx:
            fields["ctx"] = self.ctx
        try:
            jobs.update(self.job, **fields)
        except OSError as e:
            print(f"[hermes] job file: {e}")

    async def flush(self, final: bool = False, paused: bool = False) -> None:
        now = time.time()
        box = self._has_box()
        if not box and not self.steps and now - self.t0 < HEARTBEAT:
            if self.task_id and not self.saved_task:
                self._save()
            return                      # a quick answer with no card: no progress box
        if box and not (self.dirty or final) and now - self.shown < self.TICK:
            return
        if not box and final and not self.steps:
            return                      # finished before there was anything to show
        self.dirty = False
        self.shown = now
        await self._show(self._render(final, paused), self._kb(final))
        self._save()
        if not final:
            await self._ping(now)
        elif self.ping_msg is not None:
            try:
                await self.ping_msg.delete()
            except TelegramError:
                pass
            self.ping_msg = None

    async def _show(self, text: str, kb) -> None:
        """Edit the card, or post it if there is none yet (or it was deleted)."""
        try:
            if self.msg is not None:
                await self.msg.edit_text(text, parse_mode="HTML", reply_markup=kb)
                return
            if self.card:
                await self.bot.edit_message_text(text, chat_id=self.chat_id, message_id=self.card,
                                                 parse_mode="HTML", reply_markup=kb)
                return
        except TelegramError as e:
            why = str(e).lower()
            gone = isinstance(e, BadRequest) and ("not found" in why or "can't be edited" in why
                                                  or "message_id_invalid" in why)
            if self.msg is not None or not gone:
                return                  # not modified, flood control…: keep the card, try next tick
            self.card = None            # the card is gone (deleted by you): post a new one
        try:
            self.msg = await self.bot.send_message(self.chat_id, text, parse_mode="HTML",
                                                   disable_notification=True, reply_markup=kb)
        except TelegramError:
            pass

    async def _ping(self, now: float) -> None:
        if PING_EVERY <= 0 or now - self.t0 < PING_EVERY * (self.pinged + 1):
            return
        self.pinged += 1
        last = next((lb for _, lb, m in reversed(self.steps)), "") or self.note[:80] or "thinking"
        text = (f"⏳ {self.who} is still on it ({jobs.ago(self.t0)})"
                + (f" · job #{self.job}" if self.job else "") + f"\nNow: {last}")
        try:
            sent = (await self.msg.reply_text(text) if self.msg is not None
                    else await self.bot.send_message(self.chat_id, text))
            old, self.ping_msg = self.ping_msg, sent
            if old is not None:
                await old.delete()          # one notice at a time, not a pile of them
        except TelegramError:
            pass

    async def run(self, done: asyncio.Event) -> None:
        while not done.is_set():
            try:
                await asyncio.wait_for(done.wait(), timeout=1.5)
            except asyncio.TimeoutError:
                pass
            if not done.is_set():
                await self.flush()


# What decides where a request goes or what runs is shown first and in full, up to these lengths. The tool
# server refuses longer ones (MAX_URL, MAX_COMMAND in hermes/ssh-mcp/server.py).
_CARD_FULL = {"url": 300, "method": 20, "headers": 400, "host": 100, "command": 1200}
CARD_MAX = 3500       # _say shows this much


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else f"{text[:limit]}… ({len(text) - limit} more characters not shown)"


def _fmt_args(args) -> str:
    """The arguments of a request on its approval card: the destination first, Hermes's reason last."""
    if not isinstance(args, dict):
        return _cut(str(args), 600)
    lines = []
    for k, limit in _CARD_FULL.items():
        if k in args:
            v = str(args[k])
            if k == "url":        # a look-alike or right-to-left character must not pass for a plain one
                v = v.encode("ascii", "backslashreplace").decode()
            lines.append(f"{k}: " + _cut(v.replace("\n", " ⏎ "), limit))
    rest = [f"{k}: " + _cut(str(v), 600).replace("\n", "\n  ") for k, v in args.items()
            if k not in _CARD_FULL and k != "reason"]
    if rest:
        lines.append(_cut("\n".join(rest), 1000))
    if "reason" in args:
        lines.append("reason: " + _cut(" ".join(str(args["reason"]).split()), 400))
    return "\n".join(lines)


def _card_hides(tools: list, body: str) -> bool:
    """True if the card can't show the whole destination or command of every request."""
    return len(body) > CARD_MAX or any(
        len(str(t["args"].get(k, ""))) > limit for t in tools if isinstance(t.get("args"), dict)
        for k, limit in _CARD_FULL.items())


def _job_set(**fields) -> None:
    """Update this turn's job file (no-op outside a job)."""
    jid = _TURN_JOB.get()
    if not jid:
        return
    try:
        if fields.get("state") and (jobs.get(jid) or {}).get("state") == "canceled":
            fields.pop("state")     # you canceled it: that stays its state
        jobs.update(jid, **fields)
    except OSError as e:
        print(f"[hermes] job file: {e}")


DENY_REPEATS = 2      # repeats of a denied request answered automatically before giving up


def _sig(tool: dict) -> str:
    """Same tool with the same arguments = the same request. The tool server gives every held request a new
    request_id, so that one doesn't count."""
    args = tool.get("args") or {}
    if isinstance(args, dict):
        args = {k: v for k, v in args.items() if k != "request_id"}
    return f"{tool.get('name')}:{json.dumps(args, sort_keys=True, default=str)}"


async def _handle(bot, app, chat_id: int, chat_data: dict, task: dict, t0: float) -> None:
    """Show the result of one step: a final answer, an approval request, or a question."""
    task = await asyncio.to_thread(_wait, task)
    chat_data["hermes_ctx"] = task.get("contextId") or chat_data.get("hermes_ctx")
    state = _state(task)
    req = _hitl_request(task)
    if state == "input-required" and req and req.get("type") == "tool_approval_request":
        # The 8B model ignores "don't retry a denied call" and asks again and again. A
        # request you already denied in this conversation is denied again without asking;
        # after DENY_REPEATS of those the task is left alone and you are told.
        ctx = task.get("contextId") or ""
        denied = app.bot_data.setdefault("hermes_denied", {}).get(ctx, {})
        tools = req.get("tools") or []
        if tools and all(time.time() - denied.get(_sig(t), 0) < PENDING_TTL for t in tools):
            n = chat_data["hermes_redeny"] = chat_data.get("hermes_redeny", 0) + 1
            names = ", ".join(str(t.get("name")) for t in tools)
            if n > DENY_REPEATS:
                chat_data["hermes_redeny"] = 0
                await _say(bot, chat_id, f"🤖 Hermes kept asking for {names} after you denied it, "
                           "so I stopped this task.", "Ask again with more detail if you want it to "
                           "try something else.")
                _job_set(state="done", result=f"stopped: kept asking for {names} after you denied it")
                return
            hitl = {"type": "tool_approval_response", "approvals": [
                {"id": t.get("id"), "approved": False,
                 "rejection_reason": "Already denied by the owner. Do not request this again: "
                                     "stop and tell the owner what you found instead."}
                for t in tools]}
            await _run(bot, app, chat_id, chat_data, _message(None, task.get("contextId"),
                                                              task.get("id"), hitl))
            return
        chat_data["hermes_redeny"] = 0
        key = secrets.token_hex(4)
        app.bot_data.setdefault("hermes_pending", {})[key] = {
            "task_id": task.get("id"), "ctx": task.get("contextId"), "chat_id": chat_id,
            "tools": req.get("tools") or [], "ts": time.time(), "t0": t0, "agent": _agent_now(),
            "job": _TURN_JOB.get()}
        body = "\n\n".join(f"🔧 {t.get('name')}\n{_fmt_args(t.get('args'))}" for t in req.get("tools") or [])
        row = [InlineKeyboardButton("✅ Allow", callback_data=f"hm:a:{key}"),
               InlineKeyboardButton("❌ Deny", callback_data=f"hm:d:{key}")]
        foot = ""
        if _card_hides(tools, body):      # never offer Allow for something you can't read in full
            row, foot = row[1:], "⚠️ Too long to show in full, so it can only be denied. Ask for a shorter one."
        await _say(bot, chat_id, f"🤖 {_who()} wants to run this. {req.get('hint') or ''}".strip(), body,
                   InlineKeyboardMarkup([row]), foot)
        _job_set(state="waiting", task_id=task.get("id"), ctx=task.get("contextId"),
                 result="waiting for ✅ Allow: " + ", ".join(str(t.get("name")) for t in req.get("tools") or []))
        return
    if state == "input-required" and req and req.get("type") == "ask_user_request":
        qs = [q if isinstance(q, dict) else {"question": str(q)} for q in req.get("questions") or []] \
            or [{"question": _answer_text(task)}]
        key = secrets.token_hex(4)
        app.bot_data.setdefault("hermes_asks", {})[key] = {
            "task_id": task.get("id"), "ctx": task.get("contextId"), "id": req.get("id"),
            "qs": qs, "chat_id": chat_id, "ts": time.time(), "agent": _agent_now(), "job": _TURN_JOB.get()}
        chat_data["hermes_ask"] = key
        lines, rows = [], []
        for i, q in enumerate(qs, 1):
            lines.append((f"{i}. " if len(qs) > 1 else "") + str(q.get("question") or q.get("text") or ""))
            if len(qs) > 1 and q.get("choices"):
                lines.append("   options: " + " / ".join(map(str, q["choices"])))
        choices = [str(c) for c in (qs[0].get("choices") or [])][:6] if len(qs) == 1 else []
        for i in range(0, len(choices), 2):
            rows.append([InlineKeyboardButton(c[:40], callback_data=f"hm:q:{key}:{i + j}")
                         for j, c in enumerate(choices[i:i + 2])])
        foot = ("Tap an option, or reply to this message with your own answer."
                if choices else "Reply to this message with your answer"
                + (" (one line per question)." if len(qs) > 1 else "."))
        m = await _say(bot, chat_id, f"🤖 {_who()} asks:", "\n".join(lines),
                       InlineKeyboardMarkup(rows) if rows else None, foot)
        _remember(app, m, task.get("contextId"), key)
        _job_set(state="waiting", task_id=task.get("id"), ctx=task.get("contextId"),
                 result="waiting for your answer: " + " / ".join(lines)[:300])
        return
    if state == "input-required":
        await _say(bot, chat_id, "🤖 Hermes is waiting for input it can't show here.",
                   _answer_text(task) + "\n\nOpen the kagent UI on the PC to answer.")
        _job_set(state="waiting", task_id=task.get("id"), result="waiting for input (kagent UI)")
        return
    used = _tool_calls(task)
    head = f"🤖 {_who()} · {jobs.ago(t0)}" + (f" · #{_TURN_JOB.get()}" if _TURN_JOB.get() else "")
    if used:
        head += " · checked: " + ", ".join(used[:6])
    if state != "completed":
        head = f"🤖 {_who()} stopped ({state})"
    answer = _answer_text(task)
    for _ in range(GO_ON_MAX + 1):   # no text → ask for the write-up; only announced a step → carry on
        if state != "completed" or not task.get("contextId") or _full_note(task):
            break
        prompt = NUDGE_PROMPT if answer == EMPTY else GO_ON_PROMPT if announces_only(answer) else None
        if not prompt:
            break
        nxt, answer2 = await _nudge(task, prompt, answer)
        if nxt is task:
            break
        task, answer = nxt, answer2
    full = _full_note(task)
    if full:
        answer = full if answer == "(no text in the answer)" else f"{answer}\n\n{full}"
    kb = None
    if state == "completed" and "?" in answer[-300:] and task.get("contextId") and not full:
        key = secrets.token_hex(4)          # Hermes asked something: give it Yes/No buttons
        yn = app.bot_data.setdefault("hermes_yn", {})
        yn[key] = {"ctx": task.get("contextId"), "chat_id": chat_id, "ts": time.time(), "agent": _agent_now(),
                   "job": _TURN_JOB.get()}
        for k in list(yn)[:-50]:
            yn.pop(k, None)
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("✅ Yes, go ahead", callback_data=f"hm:y:{key}"),
                                    InlineKeyboardButton("❌ No", callback_data=f"hm:n:{key}")]])
    m = await _say(bot, chat_id, head, answer, kb, foot=REPLY_HINT.format(who=_who()))   # head starts with 🤖
    _remember(app, m, task.get("contextId"))
    _job_set(state="done" if state == "completed" else "failed", task_id=task.get("id"),
             ctx=task.get("contextId"), result=answer[:600], error="" if state == "completed" else state)
    # The chat's own conversation (not an alert's, which runs with a throwaway chat_data): note how
    # full it is and refresh Hermes chat's pinned bar, like a context meter.
    if (getattr(app, "chat_data", None) or {}).get(chat_id) is chat_data and task.get("contextId"):
        chat_data["hermes_used"] = _usage_total(task)
        chat_data["hermes_used_agent"] = _agent_now()
        note_conversation(task, _agent_now(), chat_data["hermes_used"])
        if state == "completed":
            await _handover(bot, chat_id, chat_data, task, chat_data["hermes_used"], bool(full))
        import ai_mode
        await ai_mode.refresh(bot, chat_id, chat_data)


async def _run(bot, app, chat_id: int, chat_data: dict, msg: dict | None, quiet: bool = False,
               timeout: int | None = None, agent: str | None = None, job: str | None = None,
               attach: str | None = None) -> bool:
    """One turn. True if Hermes answered. quiet: don't post errors (the caller falls back).
    agent: who gets it (default: the one this turn already belongs to, else /hermes status's choice).
    job: the 🧾 job this turn belongs to (default: the one already running, if any).
    attach: a kagent task id to watch instead of sending msg (a job picked up after a restart)."""
    tok = _TURN_AGENT.set(agent or _agent_now())
    jtok = _TURN_JOB.set(job or _TURN_JOB.get())
    try:
        return await _run_turn(bot, app, chat_id, chat_data, msg, quiet, timeout, attach)
    finally:
        _TURN_JOB.reset(jtok)
        _TURN_AGENT.reset(tok)


def _canceled() -> bool:
    jid = _TURN_JOB.get()
    return bool(jid) and (jobs.get(jid) or {}).get("state") == "canceled"


async def _run_turn(bot, app, chat_id: int, chat_data: dict, msg: dict | None, quiet: bool,
                    timeout: int | None, attach: str | None = None) -> bool:
    msg = _with_handover(msg, chat_data)
    done = asyncio.Event()
    typing = asyncio.create_task(_typing(bot, chat_id, done))
    job = _TURN_JOB.get() or None
    rec = jobs.get(job) if job else None
    # the box's clock counts from when the job started, also across approvals and restarts
    progress = _Progress(bot, chat_id, job, t0=(rec or {}).get("started") or None)
    ticker = asyncio.create_task(progress.run(done))
    loop = asyncio.get_running_loop()
    # A user's request may run up to JOB_MAX: after the stream's TIMEOUT the bot keeps watching
    # the task with GetTask. Alerts pass their own short timeout (the plain alert is the fallback).
    budget = timeout or max(JOB_MAX, TIMEOUT)
    if not timeout and (rec or {}).get("started"):
        # the budget is for the whole job, also across restarts (attach) and approvals
        budget = max(60, budget - int(time.time() - rec["started"]))

    def emit(kind, obj):            # called from the worker thread
        loop.call_soon_threadsafe(progress.on_event, kind, obj)

    t0 = time.time()
    go_on = False
    # the file's start time and the box's clock are the same number, set before any work begins
    _job_set(state="running", started=progress.t0, turns=(rec or {}).get("turns", 0) + 1, next_msg=None)
    try:
        if attach:
            task = await asyncio.to_thread(_wait, {"id": attach, "status": {"state": "working"}},
                                           budget, emit, 0)
        else:
            task = await asyncio.to_thread(_turn, msg, timeout, emit)
        if _state(task) not in DONE_STATES | PAUSED_STATES and task.get("id"):
            # still working after the stream's time: keep watching (and showing) it
            progress.task_id = progress.task_id or task.get("id")
            left = budget - int(time.time() - t0)
            if timeout and left <= 0:
                # an alert's short timeout is a hard limit: the plain alert goes out on time
                raise HermesUnavailable(f"no answer after {timeout}s")
            task = await asyncio.to_thread(_wait, task, left if timeout else max(60, left), emit)
        tool = _text_tool_call(task) if _state(task) == "completed" else None
        if tool and task.get("contextId"):
            # the small model sometimes writes the call as JSON instead of making it: nudge once
            nudge = (f"You wrote the {tool} call as text, so it did not run. Call the {tool} tool now "
                     "with those arguments using the tool, don't print it.")
            task = await asyncio.to_thread(_turn, _message(nudge, task["contextId"]), timeout, emit)
            if _text_tool_call(task):
                await _say(bot, chat_id, "🤖 Hermes couldn't run that.",
                           "It wrote the command as text instead of running it. Try asking directly, "
                           "e.g. \"restart sonarr\".")
                done.set()
                await progress.flush(final=True)
                _job_set(state="failed", error="wrote the tool call as text")
                return True
        await asyncio.sleep(0)      # let the last events land
        done.set()
        if _canceled():             # stopped while it finished: the card says so, no result
            progress.stopped = "cancel"
            await progress.flush(final=True)
            return True
        await progress.flush(final=True, paused=_state(task) == "input-required")
        await _after_tools(app, chat_id, task)
        _remember(app, progress.card_id, task.get("contextId"))
        await _handle(bot, app, chat_id, chat_data, task, t0)
        go_on = True                # a note that came in as it finished is sent right after
    except Interrupted as e:
        why = _stops.pop(job or "", None) or (e.args[0] if e.args else "cancel")
        progress.stopped = why
        done.set()
        await progress.flush(final=True)
        if why != "note":
            return True             # ⏹ Stop: the box says so; cancel_job already marked the job
        go_on = True
    except HermesUnavailable as e:
        await progress.flush(final=True)
        _job_set(state="failed", error=str(e)[:300], task_id=progress.task_id)
        if not quiet and not _canceled():
            await bot.send_message(chat_id, f"🤖 {_who()} offline: {e}"
                                   + (f"\n🧾 Job #{job}: 🔁 Retry in /hermes jobs" if job else ""),
                                   reply_markup=InlineKeyboardMarkup([WAKE_ROW]))
    except Exception as e:  # noqa: BLE001
        _job_set(state="failed", error=f"{type(e).__name__}: {str(e)[:300]}", task_id=progress.task_id)
        if not quiet:
            await bot.send_message(chat_id, f"🤖 {_who()} failed: {type(e).__name__}: {str(e)[:300]}")
    finally:
        done.set()
        typing.cancel()
        ticker.cancel()
        _stops.pop(job or "", None)
    if go_on and job and _notes.get(job) and (jobs.get(job) or {}).get("state") != "canceled":
        return await _note_turn(bot, app, chat_id, chat_data, job, progress.ctx, quiet, timeout)
    return go_on


def _note_prompt(notes: list[str], task_text: str = "") -> str:
    lines = "\n".join(f"- {n}" for n in notes)
    task_text = " ".join(str(task_text or "").split())[:300]
    return (f"The owner stopped you to add a note:\n{lines}\n\n"
            "Take the note into account and carry on with the task"
            + (f" (\"{task_text}\")" if task_text else "")
            + ". Use what you already found; don't repeat checks unless the note changes them.")


def _drop_pending(app, task_id: str | None) -> None:
    """Forget the ✅ Allow / question buttons of a kagent task that was stopped (they expire)."""
    if not task_id:
        return
    for name in ("hermes_pending", "hermes_asks"):
        d = app.bot_data.get(name) or {}
        for k in [k for k, v in d.items() if isinstance(v, dict) and v.get("task_id") == task_id]:
            d.pop(k, None)


async def _note_turn(bot, app, chat_id: int, chat_data: dict, job: str, ctx: str | None,
                     quiet: bool = False, timeout: int | None = None) -> bool:
    """Give the job's notes to Hermes as the next turn of the same conversation (same 🧾 job).
    A paused task (waiting for ✅ or an answer) is canceled first: the note replaces that."""
    j = jobs.get(job) or {}
    notes = _notes.pop(job, [])
    if not notes:
        return True
    if j.get("state") == "waiting" and j.get("task_id"):
        _drop_pending(app, j["task_id"])
        await asyncio.to_thread(_cancel_task, j["task_id"], j.get("agent"))
    ctx = ctx or j.get("ctx") or chat_data.get("hermes_ctx")
    if ctx and (getattr(app, "chat_data", None) or {}).get(chat_id) is chat_data:
        chat_data["hermes_ctx"] = ctx
    return await _run(bot, app, chat_id, chat_data, _message(_note_prompt(notes, j.get("text")), ctx),
                      quiet, timeout, job=job)


def _ask_answer(app, key: str, text: str):
    """Build the reply to one of Hermes's questions, or None if it expired."""
    ask = app.bot_data.get("hermes_asks", {}).pop(key, None)
    if not ask or time.time() - ask["ts"] > PENDING_TTL:
        return None, None
    n = len(ask["qs"]) or 1
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()] or [text]
    if n == 1 or len(lines) < n:
        lines = [text.strip()] * n
    hitl = {"type": "ask_user_response", "id": ask["id"],
            "answers": [{"answer": [a]} for a in lines[:n]]}
    return ask, _message(text, ask["ctx"], ask["task_id"], hitl)


# =============================================================
# 💬 Chat: one request at a time, replies carry what they reply to
# =============================================================
_queues: dict[int, asyncio.Queue] = {}    # chat → requests waiting for Hermes, in order
_workers: dict[int, asyncio.Task] = {}    # chat → the one task that runs them, one at a time
_running: set[int] = set()                # chats where Hermes is answering right now
_card_locks: dict[int, asyncio.Lock] = {}  # chat → posting a card and joining the line, in order
QUOTE_MAX = 1500


def _chat_busy(chat_id: int) -> bool:
    q = _queues.get(chat_id)
    return chat_id in _running or bool(q and not q.empty())


async def _worker(chat_id: int) -> None:
    """Runs a chat's requests one after another; exits after 10 idle minutes."""
    q = _queues[chat_id]
    while True:
        try:
            job = await asyncio.wait_for(q.get(), 600)
        except asyncio.TimeoutError:
            _workers.pop(chat_id, None)
            return
        bot, app, chat_data, build, kw, done = job
        jid = kw.get("job")
        if jid and (jobs.get(jid) or {}).get("state") == "canceled":
            q.task_done()           # canceled while it waited in line
            if not done.done():
                done.set_result(False)
            continue
        _running.add(chat_id)
        try:
            msg = build() if callable(build) else build
            if jid and not _notes.get(jid):     # 📝 notes saved before a restart
                saved = (jobs.get(jid) or {}).get("pending_notes") or []
                if saved:
                    _notes[jid] = list(saved)
            if jid and _notes.get(jid) and isinstance(msg, dict) and not msg.get("taskId") \
                    and not msg.get("metadata"):
                # 📝 notes added while it waited in line go in with the request itself
                extra = "\n".join(f"- {n}" for n in _notes.pop(jid))
                jobs.update(jid, pending_notes=[])
                msg = dict(msg, parts=[{"text": f"{_msg_text(msg)}\n\nNote from the owner:\n{extra}".strip()}])
            if jid and isinstance(msg, dict) and not msg.get("taskId"):
                jobs.update(jid, msg=msg)       # as sent: a restart before it ends can resend it
            ok = await _run(bot, app, chat_id, chat_data, msg, **kw)
        except Exception as e:  # noqa: BLE001
            print(f"[hermes] queued request failed: {type(e).__name__}: {e}")
            ok = False
        finally:
            _running.discard(chat_id)
            q.task_done()
        if not done.done():
            done.set_result(ok)


def _msg_text(msg) -> str:
    return _texts((msg or {}).get("parts")) if isinstance(msg, dict) else ""


def _was_quick(msg) -> bool | None:
    """The switch the message was sent with (_msg_text drops it, so a resend adds it back)."""
    parts = (msg or {}).get("parts") if isinstance(msg, dict) else None
    for p in parts or []:
        if isinstance(p, dict) and hermes_quick.switch_of(str(p.get("text") or "")) is not None:
            return hermes_quick.switch_of(str(p["text"]))
    return None


def _job_for(chat_id: int, chat_data: dict, build, app, agent: str | None, attach: str | None) -> str | None:
    """The job a new turn belongs to: an answer to a waiting job (same kagent task) continues
    that job; anything else gets a new job file."""
    try:
        msg = build() if callable(build) else build     # builders only make a dict: safe to call early
        task_id = attach or (msg or {}).get("taskId")
        if task_id:
            for j in jobs.active():
                if j.get("task_id") == task_id:
                    return j["id"]
        own = (getattr(app, "chat_data", None) or {}).get(chat_id) is chat_data
        text = _msg_text(msg)
        if own and text.startswith("The owner is replying to"):
            text = text.rsplit("His reply: ", 1)[-1]
        return jobs.create(chat_id, text, msg, agent or _agent_now(), "chat" if own else "alert")["id"]
    except Exception as e:  # noqa: BLE001  (no job file: the request still runs)
        print(f"[hermes] job file: {type(e).__name__}: {e}")
        return None


async def _queued(bot, app, chat_id: int, chat_data: dict, build, ack=None,
                  ack_text: str = "🤖 Hermes is looking into it…", job: str | None = None, **kw) -> bool:
    """Run one Hermes turn after the ones already running or waiting in this chat (one
    GPU, one conversation: two at once would talk over each other). build: the message,
    or a function that makes it when the turn starts, so a queued request continues the
    conversation as the previous answer left it. ack: the user's message, answered with
    ack_text now, or with a queue notice if Hermes is busy. job: the 🧾 job it continues
    (default: a new job file, or the waiting job of the same kagent task). kw goes to _run."""
    kw["job"] = job or _job_for(chat_id, chat_data, build, app, kw.get("agent"), kw.get("attach"))
    if kw["job"]:
        _taken.add(kw["job"])
    if kw["job"] and isinstance(build, dict) and build.get("taskId"):
        try:    # your answer / ✅ for a waiting task: kept until it is sent, so a restart replays it
            jobs.update(kw["job"], state="queued", next_msg=build)
        except OSError as e:
            print(f"[hermes] job file: {e}")
    q = _queues.setdefault(chat_id, asyncio.Queue())
    done = asyncio.get_running_loop().create_future()
    # The card is posted before the request joins the line, so the turn finds it and edits it
    # (no second box). The per-chat lock keeps requests in the order they came in.
    async with _card_locks.setdefault(chat_id, asyncio.Lock()):
        ahead = q.qsize() + (1 if chat_id in _running else 0)
        if ack is not None:
            notice = (ack_text if not ahead else
                      "⏳ Queued: Hermes is still on the previous request. This one starts right after"
                      + (f" ({ahead} ahead of it)." if ahead > 1 else "."))
            if kw["job"]:
                notice += f"\n🧾 Job #{kw['job']}"
            try:
                # this reply is the job's card: the turn edits it with its steps, ⏹ Stop and 📝 Note
                # are on it from the start, and it folds into one line when the job ends
                card = await ack.reply_text(notice, reply_markup=_job_kb(kw["job"]))
                if kw["job"] and isinstance(getattr(card, "message_id", None), int):
                    jobs.update(kw["job"], progress_msg=card.message_id)
            except (TelegramError, OSError):
                pass
        q.put_nowait((bot, app, chat_data, build, kw, done))
    w = _workers.get(chat_id)
    if w is None or w.done():
        _workers[chat_id] = asyncio.create_task(_worker(chat_id))
    return await done


def _is_hermes_msg(m, bot_id: int | None) -> bool:
    """A message the bot posted for Hermes (also ones from before a restart, which the
    reply map has forgotten)."""
    u = getattr(m, "from_user", None)
    if not (u and u.is_bot and (bot_id is None or u.id == bot_id)):
        return False
    t = m.text or m.caption or ""
    first = t.split("\n", 1)[0]
    return t.startswith("🤖") or "Hermes" in first or any(h in t for h in _REPLY_HINTS)


def _with_quote(text: str, m) -> str:
    """The user's words, plus the message they replied to, so Hermes knows what 'this' is."""
    q = ((getattr(m, "text", None) or getattr(m, "caption", None) or "") if m is not None else "").strip()
    for h in _REPLY_HINTS:
        q = q.replace(h, "")
    q = q.strip()
    if not q:
        return text
    if len(q) > QUOTE_MAX:
        q = q[:QUOTE_MAX] + " …"
    u = getattr(m, "from_user", None)
    who = "an earlier message from the bot" if (u and u.is_bot) else "an earlier message of his"
    return f"The owner is replying to {who}:\n\"\"\"\n{q}\n\"\"\"\n\nHis reply: {text}"


async def on_reply(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """A reply to one of Hermes's messages answers it, or gives it the next step."""
    msg = update.message
    if msg is None or msg.reply_to_message is None or not msg.text or not _is_owner(update):
        return
    old = msg.reply_to_message
    prompt = context.application.bot_data.get("hermes_note_req", {}).pop(f"{msg.chat_id}:{old.message_id}", None)
    nid = prompt or _job_by_box(msg.chat_id, old.message_id)
    if nid:                         # 📝 a reply to a job's progress box or its note prompt
        if prompt:                  # the "reply with your note" prompt has done its job
            try:
                await old.delete()
            except (TelegramError, AttributeError):
                pass
        note = await add_note(context.application, nid, msg.text)
        try:
            await msg.reply_text(note)
        except TelegramError:
            pass
        raise ApplicationHandlerStop
    ref = context.application.bot_data.get("hermes_msgs", {}).get(old.message_id)
    if not ref and not _is_hermes_msg(old, getattr(context.bot, "id", None)):
        return                      # a reply to something else: not for Hermes
    app, chat_id = context.application, msg.chat_id
    out = None
    if ref and ref.get("ask") and ref["ask"] in app.bot_data.get("hermes_asks", {}):
        _, out = _ask_answer(app, ref["ask"], msg.text)       # a plain answer to its question
        context.chat_data.pop("hermes_ask", None)
    if out is None:
        # Continue that message's conversation (a fresh one if the bot restarted since), and
        # quote it: on an old message, "this" means that message, not Hermes's last one.
        ctx = ref["ctx"] if ref else None
        text = _with_quote(msg.text, old)
        out = _message(text, ctx, quick=quick_ask(text, (ref or {}).get("agent")))
    if ref:
        context.chat_data["hermes_ctx"] = ref["ctx"]
    else:
        context.chat_data.pop("hermes_ctx", None)
    # an old message's conversation belongs to the agent that wrote it, whichever is picked now
    app.create_task(_queued(context.bot, app, chat_id, context.chat_data, out, ack=msg,
                            ack_text="🤖 On it…", agent=(ref or {}).get("agent")))
    raise ApplicationHandlerStop


# =============================================================
# 🗑 Library cleanup: rescan after a removal, empty the trash later
# =============================================================
TRASH_DAYS = int(_env("HERMES_TRASH_DAYS", "14") or "14")
MEDIA_ROOTS = [p for p in _env("HERMES_MEDIA_ROOTS", "/storage/shows,/storage/movies").split(",") if p]
JF_URL = (_env("JELLYFIN_URL", "") or "http://127.0.0.1:8096").rstrip("/")
JF_KEY = _env("JELLYFIN_API_KEY", "")
_TRASH_RE = re.compile(r"^\.hermes-trash-(\d{8})-.+")
_MOVED_RE = re.compile(r"(?:moved|restored): (/\S.*?) -> (/\S.*?)(?:[\"'\\]|\s*$)", re.M)
_done_calls: set[str] = set()


def _moves(task: dict) -> list[tuple[str, str]]:
    """(from, to) for every remove_media / restore_media that succeeded in this turn."""
    out = []
    for a in task.get("artifacts") or []:
        for p in a.get("parts") or []:
            d = p.get("data") if isinstance(p, dict) else None
            if not (isinstance(d, dict) and d.get("name") in ("remove_media", "restore_media")
                    and "response" in d):
                continue
            key = f"{task.get('id')}:{d.get('id')}"
            if key in _done_calls:
                continue
            for m in _MOVED_RE.finditer(json.dumps(d["response"]).replace("\\n", "\n")):
                _done_calls.add(key)
                out.append((m.group(1).strip(), m.group(2).strip()))
    return out


def _jellyfin_refresh() -> str:
    if not JF_KEY:
        return "Jellyfin: no JELLYFIN_API_KEY"
    req = urllib.request.Request(f"{JF_URL}/Library/Refresh", data=b"", method="POST",
                                 headers={"Authorization": f'MediaBrowser Token="{JF_KEY}"'})
    try:
        with urllib.request.urlopen(req, timeout=15):
            return "Jellyfin: rescanning"
    except Exception as e:  # noqa: BLE001
        return f"Jellyfin: {type(e).__name__}"


def _rescan(path: str) -> str:
    parent = os.path.dirname(path.rstrip("/"))
    try:
        import mediamounts
        ok, info = mediamounts.scan_host_path(parent)
        plex = f"Plex: {'rescanning ' + info if ok else info}"
    except Exception as e:  # noqa: BLE001
        plex = f"Plex: {type(e).__name__}"
    return f"{plex} · {_jellyfin_refresh()}"


async def _after_tools(app, chat_id: int, task: dict) -> None:
    for src, dst in _moves(task):
        note = await asyncio.to_thread(_rescan, dst)
        restored = not os.path.basename(dst).startswith(".hermes-trash-")
        head = (f"♻️ Restored {os.path.basename(dst)}" if restored else
                f"🗑 Removed {os.path.basename(src)} (kept {TRASH_DAYS} days, then emptied; "
                "ask Hermes to restore it)")
        kb = None if restored else _delete_kb(app, [dst], "🔥 Delete now")
        try:
            await app.bot.send_message(chat_id, f"{head}\n{note}", reply_markup=kb)
        except TelegramError:
            pass


def _safe_trash(path: str) -> bool:
    """Only a real .hermes-trash-* folder at most two levels inside a media root (on the machine
    with the media drives: the media PC when MEDIA_HOST is set)."""
    import media_host
    if not _TRASH_RE.match(os.path.basename(path)) or ".." in path.split("/"):
        return False
    for root in MEDIA_ROOTS:
        root = root.rstrip("/")
        rel = path[len(root) + 1:] if path.startswith(root + "/") else None
        if not rel or rel.count("/") > 1:
            continue
        if media_host.remote():   # same checks there: a real folder, no symlink on the way
            rc, out = media_host.run(f"test -d {shlex.quote(path)} && readlink -f {shlex.quote(path)}", 15)
            return rc == 0 and out.strip() == path
        return os.path.realpath(path) == path and os.path.isdir(path)
    return False


def _rmtree(path: str) -> None:
    """Delete a trash folder that passed _safe_trash, where the drives are."""
    import media_host
    if media_host.remote():
        rc, out = media_host.run(f"rm -rf -- {shlex.quote(path)}", 300)
        if rc != 0:
            raise OSError(rc, out.strip()[-200:] or "rm failed")
        return
    shutil.rmtree(path)


def _delete_kb(app, paths: list[str], label: str) -> InlineKeyboardMarkup:
    key = secrets.token_hex(4)
    dels = app.bot_data.setdefault("hermes_del", {})
    dels[key] = {"paths": paths, "ts": time.time()}
    for k in list(dels)[:-50]:
        dels.pop(k, None)
    return InlineKeyboardMarkup([[InlineKeyboardButton(label, callback_data=f"hm:x:{key}")]])


def _label(path: str) -> str:
    return os.path.basename(path)[len(".hermes-trash-") + 9:] or os.path.basename(path)


def _delete_now(paths: list[str]) -> tuple[list[str], list[str]]:
    gone, failed = [], []
    for p in paths:
        if not _safe_trash(p):
            failed.append(f"{_label(p)} (not in the trash any more)")
            continue
        try:
            _rmtree(p)
            gone.append(_label(p))
        except OSError as e:
            failed.append(f"{_label(p)} ({e.strerror or e})")
    return gone, failed


async def _trash_view(app, chat_id: int) -> None:
    items = await asyncio.to_thread(_trash_dirs)
    if not items:
        await app.bot.send_message(chat_id, "🗑 Hermes's trash is empty.")
        return
    lines, rows = [f"🗑 <b>Removed, waiting to be emptied</b> (after {TRASH_DAYS} days)"], []
    for i, (path, day) in enumerate(sorted(items, key=lambda x: x[1])[:10], 1):
        size = await asyncio.to_thread(_msh, f"timeout 20 du -sh {shlex.quote(path)} 2>/dev/null | cut -f1", 25)
        lines.append(f"{i}. {html.escape(_label(path))} · {size or '?'} · removed {day[:4]}-{day[4:6]}-{day[6:]}")
        rows.append(_delete_kb(app, [path], f"🔥 Delete #{i} now").inline_keyboard[0])
    if len(items) > 1:
        rows.append(_delete_kb(app, [p for p, _ in items], "🔥 Empty all now").inline_keyboard[0])
    lines.append("To bring one back, ask Hermes: <i>restore &lt;name&gt;</i>")
    await app.bot.send_message(chat_id, "\n".join(lines), parse_mode="HTML",
                               reply_markup=InlineKeyboardMarkup(rows))


def _trash_dirs() -> list[tuple[str, str]]:
    """(path, YYYYMMDD) of every .hermes-trash-* folder in the libraries."""
    import media_host
    found = []
    if media_host.remote():
        roots = " ".join(shlex.quote(r.rstrip("/")) for r in MEDIA_ROOTS)
        out = _msh(f"find {roots} -mindepth 1 -maxdepth 2 -type d -name '.hermes-trash-*' 2>/dev/null", 60)
        for path in out.splitlines():
            m = _TRASH_RE.match(os.path.basename(path))
            if m and not os.path.basename(os.path.dirname(path)).startswith("."):
                found.append((path, m.group(1)))
        return found
    for root in MEDIA_ROOTS:
        try:
            tops = list(os.scandir(root))
        except OSError:
            continue
        for e in tops:
            m = _TRASH_RE.match(e.name)
            if m and e.is_dir(follow_symlinks=False):
                found.append((e.path, m.group(1)))
            elif e.is_dir(follow_symlinks=False) and not e.name.startswith("."):
                try:
                    for s2 in os.scandir(e.path):
                        m2 = _TRASH_RE.match(s2.name)
                        if m2 and s2.is_dir(follow_symlinks=False):
                            found.append((s2.path, m2.group(1)))
                except OSError:
                    pass
    return found


def _purge() -> list[str]:
    cutoff = time.strftime("%Y%m%d", time.localtime(time.time() - TRASH_DAYS * 86400))
    gone = []
    for path, day in _trash_dirs():
        if day < cutoff and _safe_trash(path):
            try:
                _rmtree(path)
                gone.append(os.path.basename(path)[len(".hermes-trash-") + 9:])
            except OSError as e:
                print(f"[hermes] couldn't empty {path}: {e}")
    return gone


async def purge_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    gone = await asyncio.to_thread(_purge)
    if gone and OWNER_ID:
        try:
            await context.bot.send_message(OWNER_ID, f"🗑 Emptied after {TRASH_DAYS} days: " + ", ".join(gone[:20]))
        except TelegramError:
            pass


_WATCH_RE = re.compile(r"\b(?:(?:recommend|suggest)\w*\b(?:\W+\w+){0,3}?\W+(?:movies?|shows?|series|films?|"
                       r"something to watch|to watch)|something to watch|what (?:should|can|to) (?:i |we )?watch|"
                       r"find me (?:a |something )?(?:movie|show|film|series|to watch))\b", re.I)


IMPROVE_PROMPT = ("Improve the code: follow the IMPROVING THE CODE playbook. Find ONE small, real security or UI "
                   "problem in your-github-user/homelab-as-code, check it, fix it in your sandbox, and report it. "
                   "File the issue with the diff only after my approval.")
# The Coder has other tools (code_search / code_read / stage_edit, no issues) and a small window (24k):
# a budget keeps it from re-reading files until there's no room left for the answer.
IMPROVE_PROMPT_CODER = (
    "Improve the code: find ONE small, real security or UI problem in scripts/gsbot/ and fix it. "
    "Budget: at most 10 tool calls. Start with code_search for risky patterns (shell=True, verify=False, "
    "eval(, user text in parse_mode HTML without html.escape, owner-only actions without a "
    "TELEGRAM_ALLOWED_USER_ID check). code_read at most 60 lines at a time, and never read lines you "
    "already have. If it's real: stage_edit (one file, under 30 lines), then show_change. Then write your "
    "report: the problem (file and line), why it matters, the diff. Don't open_pr until I say so. "
    "If nothing real turns up, say what you checked.")
# Sent once, in the same conversation, when a turn ends with no answer text (the model spent its reply
# on tool calls or private reasoning): the work is in the conversation, it only needs writing up.
NUDGE_PROMPT = ("You finished without writing an answer. Write it now, in plain sentences, from what you "
                "already found. Don't call any more tools.")
EMPTY = "(no text in the answer)"
# Small models often end a turn by announcing work instead of doing it ("Let me examine…", "I'll start
# with…"). Such a reply is short, has no finding, and ends promising more: tell it to carry on.
GO_ON_PROMPT = ("Go on: do that now with your tools, without announcing it first. When you're done, write "
                "your report: what you found (file and line) and the diff, or what you checked.")
_INTENT = re.compile(r"(?i)\b(let me|i'll|i will|i am going to|i'm going to|next,? i|now i|first,? i)\b")
GO_ON_MAX = 2


def announces_only(answer: str) -> bool:
    """A reply that only says what the agent will do next: short, ends on an intent, no diff or report."""
    a = (answer or "").strip()
    if not a or a == EMPTY or len(a) > 600 or "```" in a or "@@" in a or "?" in a[-80:]:
        return False
    last = re.split(r"(?<=[.!:])\s+", a)[-1]
    return bool(_INTENT.search(last)) or a.endswith(":")


async def hermes_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_owner(update):
        return
    args = context.args or []
    low = args[0].lower() if args else ""
    chat_id = update.effective_chat.id
    if not URL:
        await update.message.reply_text("🤖 Hermes isn't set up: add HERMES_URL to .env.")
        return
    import ai_mode
    if not args:        # /hermes alone: sticky chat, plain messages go to Hermes until /exit
        await ai_mode.enter(context.bot, chat_id, "hermes", context.chat_data)
        await update.message.reply_text(
            "/hermes <problem or question> · /hermes new · /hermes chats · /hermes jobs · /hermes stop · /hermes note <text> · /hermes improve · /hermes status · /hermes watch · /hermes trash · /hermes answer <text>\n"
            "e.g. /hermes Plex doesn't show the new episodes")
        return
    if low == "new" and len(args) == 1:
        new_conversation(context.chat_data)
        await update.message.reply_text(f"🆕 New {_who(current_agent())} conversation.")
        await ai_mode.enter(context.bot, chat_id, "hermes", context.chat_data)
        await ai_mode.refresh(context.bot, chat_id, context.chat_data)
        return
    if low in ("chats", "convos") and len(args) == 1:
        text, kb = conversations_view(context.chat_data)
        await _panel(context.bot, context.application, chat_id, text, kb)
        return
    if low in ("jobs", "job"):
        if len(args) > 1 and args[1].lower() != "all":
            text, kb = job_view(args[1].lstrip("#"))
        else:
            text, kb = jobs_view(show_all=len(args) > 1)
        await _panel(context.bot, context.application, chat_id, text, kb)
        return
    if low in ("stop", "cancel") and len(args) <= 2:
        jid = _job_to_act_on(chat_id, args[1] if len(args) > 1 else "")
        await update.message.reply_text(await cancel_job(jid, context.application) if jid
                                        else "Nothing is running. /hermes jobs lists the jobs.")
        return
    if low == "note":
        rest = args[1:]
        jid = _job_to_act_on(chat_id, rest[0] if rest and rest[0].startswith("#") else "")
        if rest and rest[0].startswith("#"):
            rest = rest[1:]
        if not jid:
            await update.message.reply_text("No job to add a note to. /hermes jobs lists them.")
        elif not rest:
            await ask_note(context.bot, chat_id, context.application, jid)
        else:
            await update.message.reply_text(await add_note(context.application, jid, " ".join(rest)))
        return
    if low == "status" and len(args) == 1:
        text, kb = await _status_now()
        await update.message.reply_text(text, reply_markup=kb)
        return
    if low == "improve" and len(args) == 1:     # a fresh conversation: one small security/UI fix
        chat_data = context.chat_data
        chat_data.pop("hermes_ctx", None)
        await ai_mode.enter(context.bot, chat_id, "hermes", chat_data)
        context.application.create_task(_queued(
            context.bot, context.application, chat_id, chat_data,
            lambda: _message(IMPROVE_PROMPT_CODER if _who() == "Coder" else IMPROVE_PROMPT,
                             chat_data.get("hermes_ctx")), ack=update.message,
            ack_text=f"🔧 {_who()} is looking for one small security or UI fix in the repo…"))
        return
    if low == "trash" and len(args) == 1:
        await _trash_view(context.application, chat_id)
        return
    if low == "watch" and len(args) == 1:
        facts = await asyncio.to_thread(_snapshot)
        await _say(context.bot, chat_id, "🤖 What the watcher sees now", facts)
        return
    if low == "answer" and len(args) > 1:
        key = context.chat_data.pop("hermes_ask", None)
        ask, msg = _ask_answer(context.application, key, " ".join(args[1:])) if key else (None, None)
        if not msg:
            await update.message.reply_text("Hermes didn't ask anything (or the question expired).")
            return
        context.application.create_task(
            _queued(context.bot, context.application, chat_id, context.chat_data, msg,
                    agent=ask.get("agent"), job=ask.get("job")))
        return
    text = " ".join(args)
    if _WATCH_RE.search(text):      # "what should I watch?": the full list from /tonight, not one title
        try:
            import tonight
            await update.message.reply_text("🍿 <b>What's the vibe tonight?</b> (I'll show you 10 picks)",
                                            parse_mode="HTML", reply_markup=tonight._vibe_kb())
            return
        except Exception:  # noqa: BLE001
            pass
    if update.message.reply_to_message is not None:     # "/hermes why?" as a reply to an alert, a log…
        text = _with_quote(text, update.message.reply_to_message)
    chat_data = context.chat_data
    await ai_mode.enter(context.bot, chat_id, "hermes", chat_data)   # follow-ups need no /hermes
    context.application.create_task(_queued(
        context.bot, context.application, chat_id, chat_data,
        lambda: _message(text, chat_data.get("hermes_ctx"), quick=quick_ask(text)),   # the conversation as it is when it starts
        ack=update.message))


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not _is_owner(update):
        await q.answer("Not allowed.")
        return
    try:
        _, action, key = q.data.split(":", 2)
    except ValueError:
        await q.answer()
        return
    if action == "z":                       # an already-pressed button (_done_kb): nothing to do
        await q.answer()
        return
    if action == "v":                       # 💬 conversations: l = list, r<key> = resume, d<key> = drop
        op, key = key[:1], key[1:]
        if op == "r":
            ok, note = resume_conversation(context.application, context.chat_data, key)
            await q.answer(note[:180], show_alert=not ok)
            if ok:
                import ai_mode
                chat_id = q.message.chat_id if getattr(q, "message", None) else update.effective_chat.id
                await ai_mode.enter(context.bot, chat_id, "hermes", context.chat_data)
                await ai_mode.refresh_all(context.bot, context.application)
        elif op == "d":
            await q.answer("Removed from the list" if remove_conversation(key) else "Already gone")
        else:
            await q.answer()
        text, kb = conversations_view(context.chat_data)
        try:
            if op == "l":       # from the pinned bar: one list in the chat, the older one goes
                chat_id = q.message.chat_id if getattr(q, "message", None) else update.effective_chat.id
                await _panel(context.bot, context.application, chat_id, text, kb)
            else:
                await q.edit_message_text(text, reply_markup=kb)
        except TelegramError:
            pass
        return
    if action == "j":   # 🧾 jobs: l list, a all, k clear finished, s<id> show, c<id> stop, r<id> retry;
        op, jid = key[:1], key[1:]          # from the card: x<id> stop, n<id> add a note (box stays)
        chat_id = q.message.chat_id if getattr(q, "message", None) else update.effective_chat.id
        if op == "x":
            await q.answer((await cancel_job(jid, context.application))[:180])
            return
        if op == "n":
            j = jobs.get(jid)
            if not j or j.get("state") == "canceled":
                await q.answer("This job is gone or was stopped.", show_alert=True)
                return
            await q.answer()
            await ask_note(context.bot, chat_id, context.application, jid)
            return
        note = ""
        show_all = op == "a"
        if op == "c":
            note = await cancel_job(jid, context.application)
        elif op == "r":
            note = await retry_job(context.application, jid)
        elif op == "k":
            n = await asyncio.to_thread(jobs.clear_finished)
            note = f"🧹 Cleared {n} finished job{'s' if n != 1 else ''}." if n else "Nothing to clear."
        await q.answer(note[:180] or None)
        text, kb = job_view(jid) if op in ("s", "c") else jobs_view(show_all=show_all)
        try:
            await q.edit_message_text(text, reply_markup=kb)    # the list is one panel: edited in place
        except TelegramError:
            pass
        return
    if action == "m":                       # /hermes status: switch to another agent (model)
        ok, note = switch_agent(context.application, int(key) if key.isdigit() else -1)
        await q.answer(note, show_alert=not ok and "still answering" in note)
        if not ok:
            return
        text, kb = await _status_now()
        try:
            await q.edit_message_text(text, reply_markup=kb)
        except TelegramError:
            pass
        import ai_mode
        await ai_mode.refresh_all(context.bot, context.application)
        return
    if action in ("x", "X", "c"):
        dels = context.application.bot_data.get("hermes_del", {})
        p = dels.get(key)
        if not p or time.time() - p["ts"] > PENDING_TTL:
            await q.answer("This button expired. Use /hermes trash.", show_alert=True)
            return
        names = ", ".join(_label(x) for x in p["paths"][:8]) + (" …" if len(p["paths"]) > 8 else "")
        if action == "c":
            dels.pop(key, None)
            await q.answer("Kept")
            try:
                await q.edit_message_reply_markup(None)
            except TelegramError:
                pass
            return
        if action == "x":
            await q.answer()
            await q.message.reply_text(
                f"⚠️ Delete {names} forever?\nThis can't be undone: the files are gone for good.",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("🔥 Yes, delete forever", callback_data=f"hm:X:{key}"),
                    InlineKeyboardButton("✋ Keep", callback_data=f"hm:c:{key}")]]))
            return
        dels.pop(key, None)
        await q.answer("Deleting…")
        try:
            await q.edit_message_reply_markup(None)
        except TelegramError:
            pass
        gone, failed = await asyncio.to_thread(_delete_now, p["paths"])
        text = ("🔥 Deleted for good: " + ", ".join(gone) if gone else "Nothing was deleted.") \
            + ("\n⚠️ Skipped: " + "; ".join(failed) if failed else "")
        await q.message.reply_text(text)
        return
    if action in ("y", "n"):
        p = context.application.bot_data.get("hermes_yn", {}).pop(key, None)
        if not p or time.time() - p["ts"] > PENDING_TTL:
            await q.answer("This question expired or was already answered.")
            return
        yes = action == "y"
        await q.answer("Yes" if yes else "No")
        try:
            await q.edit_message_reply_markup(_done_kb("👉 Yes, go ahead" if yes else "👉 No"))
        except TelegramError:
            pass
        text = ("Yes, go ahead with what you suggested." if yes
                else "No, don't change anything. Leave it as it is.")
        context.chat_data["hermes_ctx"] = p["ctx"]
        jid = p.get("job") if p.get("job") and jobs.get(p["job"]) else None
        if jid:     # the same job goes on, on the same card; its clock counts from now
            try:
                jobs.update(jid, state="queued", task_id=None, started=None, finished=None, error="")
            except OSError as e:
                print(f"[hermes] job file: {e}")
        context.application.create_task(_queued(context.bot, context.application, p["chat_id"],
                                                context.chat_data, _message(text, p["ctx"]),
                                                agent=p.get("agent"), job=jid))
        return
    if action == "q":
        key, _, idx = key.partition(":")
        ask = context.application.bot_data.get("hermes_asks", {}).get(key)
        choices = (ask["qs"][0].get("choices") or []) if ask and ask.get("qs") else []
        if not ask or not idx.isdigit() or int(idx) >= len(choices):
            await q.answer("This question expired or was already answered.")
            return
        choice = str(choices[int(idx)])
        ask, msg = _ask_answer(context.application, key, choice)
        if msg is None:
            await q.answer("This question expired.")
            return
        context.chat_data.pop("hermes_ask", None)
        await q.answer(choice[:180])
        try:
            await q.edit_message_reply_markup(_done_kb(f"👉 {choice}"))
        except TelegramError:
            pass
        context.application.create_task(
            _queued(context.bot, context.application, q.message.chat_id, context.chat_data, msg,
                    agent=ask.get("agent"), job=ask.get("job")))
        return
    pending = context.application.bot_data.setdefault("hermes_pending", {})
    for k in [k for k, v in pending.items() if time.time() - v["ts"] > PENDING_TTL]:
        pending.pop(k, None)
    p = pending.pop(key, None)
    if not p:
        await q.answer("This request expired or was already answered.")
        return
    approved = action == "a"
    await q.answer("Allowed" if approved else "Denied")
    # The request is done with: its message goes, and the job's card shows what you decided
    # (the next turn edits the card). If it can't be deleted, it keeps one inert button.
    what = "; ".join(_step_label(str(t.get("name")), t.get("args")) for t in p["tools"])[:200]
    j = jobs.get(p["job"]) if p.get("job") else None
    if j:
        try:    # a full or missing jobs folder must not swallow your decision
            jobs.update(p["job"], steps=list(j.get("steps") or [])[-29:]
                        + [f"{'👍' if approved else '👎'} you {'allowed' if approved else 'denied'}: {what}"])
        except OSError as e:
            print(f"[hermes] job file: {e}")
    try:
        if not (j and j.get("progress_msg")):
            raise TelegramError("no card to carry the decision")
        await q.message.delete()
    except TelegramError:
        try:
            await q.edit_message_reply_markup(_done_kb("✅ Allowed" if approved else "❌ Denied"))
        except TelegramError:
            pass
    if not approved:
        seen = context.application.bot_data.setdefault("hermes_denied", {}).setdefault(p["ctx"] or "", {})
        for t in p["tools"]:
            seen[_sig(t)] = time.time()
    hitl = {"type": "tool_approval_response", "approvals": [
        {"id": t.get("id"), "approved": approved,
         **({} if approved else {"rejection_reason": "Denied by the owner in Telegram. "
                                                     "Do not request this again."})}
        for t in p["tools"]]}
    msg = _message(None, p["ctx"], p["task_id"], hitl)
    context.application.create_task(
        _queued(context.bot, context.application, p["chat_id"], context.chat_data, msg,
                agent=p.get("agent"), job=p.get("job")))


# =============================================================
# 🧾 Jobs: /hermes jobs, cancel, retry, and picking work up after a restart
# =============================================================
def _expire_waiting(now: float | None = None) -> None:
    """A job waiting for your ✅ or answer longer than the buttons live (PENDING_TTL) can't go on:
    it ends as interrupted (🔁 Retry runs it again) instead of staying "active" for ever."""
    now = now or time.time()
    for j in jobs.active():
        if j.get("state") == "waiting" and now - (j.get("updated") or 0) > PENDING_TTL:
            jobs.update(j["id"], state="interrupted", error="nobody answered in time")


def jobs_view(limit: int = 8, show_all: bool = False):
    """/hermes jobs: one panel. By default only your own requests that are active or ended in the
    last 24 h; 👁 All shows alerts and older ones too. 🧹 clears the finished ones."""
    _expire_waiting()
    all_ = jobs.all_jobs()
    if not all_:
        return "🧾 No Hermes jobs yet. Every /hermes request becomes one.", None
    now = time.time()
    pick = all_ if show_all else jobs.recent(now)
    shown = pick[:limit]
    act = sum(1 for j in all_ if j.get("state") in jobs.ACTIVE)
    hidden = len(all_) - len(shown)
    head = f"🧾 Hermes jobs · {act} active" + (" · all" if show_all else " · last 24 h")
    if hidden:
        head += f" · {hidden} more hidden" if not show_all else f" · {hidden} older not shown"
    lines = [head, ""] + ([jobs.line(j, now) for j in shown] or ["Nothing in the last 24 h."])
    rows = []
    for j in shown:
        st, jid = j.get("state"), j["id"]
        if st in jobs.ACTIVE:
            rows.append([InlineKeyboardButton(f"🔎 #{jid}", callback_data=f"hm:j:s{jid}"),
                         InlineKeyboardButton("📝 Note", callback_data=f"hm:j:n{jid}"),
                         InlineKeyboardButton("⏹ Stop", callback_data=f"hm:j:c{jid}")])
        elif st in ("failed", "interrupted") and j.get("source") == "chat":
            rows.append([InlineKeyboardButton(f"🔎 #{jid}", callback_data=f"hm:j:s{jid}"),
                         InlineKeyboardButton("🔁 Retry", callback_data=f"hm:j:r{jid}")])
    rows = rows[:6]
    bottom = [InlineKeyboardButton("🔄 Refresh", callback_data="hm:j:a" if show_all else "hm:j:l"),
              InlineKeyboardButton("🙈 Recent" if show_all else "👁 All",
                                   callback_data="hm:j:l" if show_all else "hm:j:a")]
    if len(all_) > act:
        bottom.append(InlineKeyboardButton("🧹 Clear finished", callback_data="hm:j:k"))
    rows.append(bottom)
    return "\n".join(lines)[:4000], InlineKeyboardMarkup(rows)


async def _panel(bot, app, chat_id: int, text: str, kb) -> None:
    """Post a list (/hermes jobs, /hermes chats) as this chat's one Hermes panel: the previous
    panel is deleted, so asking again doesn't stack lists. Buttons on it edit it in place."""
    panels = app.bot_data.setdefault("hermes_panel", {})
    old = panels.pop(chat_id, None)
    if old:
        try:
            await bot.delete_message(chat_id, old)
        except TelegramError:
            pass                        # older than 48 h or already gone: it just stays
    m = await bot.send_message(chat_id, text, reply_markup=kb)
    if isinstance(getattr(m, "message_id", None), int):
        panels[chat_id] = m.message_id


def job_view(jid: str):
    j = jobs.get(jid)
    if not j:
        return f"No job #{jid}. /hermes jobs lists them.", None
    st = j.get("state", "?")
    lines = [jobs.line(j), "", f"Agent: {_who(j.get('agent'))} · from: {j.get('source', 'chat')}"]
    if j.get("steps"):
        lines += ["", "Steps:"] + [f"  {x}" for x in j["steps"][-10:]]
    if j.get("result"):
        lines += ["", "Result:", str(j["result"])[:1200]]
    if j.get("error"):
        lines += ["", f"Error: {j['error']}"]
    if j.get("notes"):
        lines += ["", "Your notes:"] + [f"  📝 {n[:200]}" for n in j["notes"][-5:]]
    row = []
    if st in jobs.ACTIVE:
        row.append(InlineKeyboardButton("📝 Add note", callback_data=f"hm:j:n{jid}"))
        row.append(InlineKeyboardButton("⏹ Stop", callback_data=f"hm:j:c{jid}"))
    elif j.get("source") == "chat":
        row.append(InlineKeyboardButton("🔁 Run again", callback_data=f"hm:j:r{jid}"))
    row.append(InlineKeyboardButton("🧾 All jobs", callback_data="hm:j:l"))
    return "\n".join(lines)[:4000], InlineKeyboardMarkup([row])


def _cancel_task(task_id: str, agent: str | None) -> bool:
    tok = _TURN_AGENT.set(agent or _agent_now())
    try:
        _rpc("CancelTask", {"id": task_id}, 15)
        return True
    except HermesUnavailable as e:
        print(f"[hermes] CancelTask {task_id}: {e}")
        return False
    finally:
        _TURN_AGENT.reset(tok)


async def cancel_job(jid: str, app=None) -> str:
    """⏹ Stop a job: queued ones never start, a running one stops at once (its box says so),
    a waiting one's buttons stop working. The kagent task on the PC is canceled too."""
    j = jobs.get(jid)
    if not j:
        return "No such job."
    if j.get("state") not in jobs.ACTIVE:
        return f"Job #{jid} already {j.get('state')}."
    jobs.update(jid, state="canceled", error="stopped by you")
    _notes.pop(jid, None)
    if j.get("state") == "running":
        _stops[jid] = "cancel"
        _cut_stream(jid)
    elif app is not None:       # queued or waiting: no turn will fold its card, so do it here
        await _card_set(app.bot, int(j.get("chat_id") or OWNER_ID), jid,
                        f"<b>⏹ You stopped job #{html.escape(jid)}</b>")
    if app is not None:
        _drop_pending(app, j.get("task_id"))
    if j.get("task_id"):
        stopped = await asyncio.to_thread(_cancel_task, j["task_id"], j.get("agent"))
        return (f"⏹ Stopped #{jid}." if stopped else
                f"⏹ Stopped #{jid} here. Hermes may finish its current step on the PC; the result is dropped.")
    return f"⏹ Stopped #{jid}."


async def add_note(app, jid: str, text: str) -> str:
    """📝 Give a job extra guidance. Running: Hermes stops its current turn and starts again in the
    same conversation with the note. Queued: the note goes in with the request. Waiting for your ✅
    or answer: that request is dropped and Hermes goes on with the note. Finished: a follow-up turn."""
    j = jobs.get(jid)
    if not j:
        return "No such job."
    text = (text or "").strip()[:1500]
    if not text:
        return "The note is empty."
    st = j.get("state")
    if st == "canceled":
        return f"Job #{jid} was stopped. Send a new request instead."
    jobs.update(jid, notes=list(j.get("notes") or []) + [text])
    chat_id = int(j.get("chat_id") or OWNER_ID)
    chat_data = _chat_data(app, chat_id) if j.get("source") == "chat" else {}
    if st == "queued":
        _notes.setdefault(jid, []).append(text)
        jobs.update(jid, pending_notes=list(_notes[jid]))    # kept across a bot restart
        return f"📝 Added to job #{jid}. Hermes gets it when the job starts."
    if st == "running":
        _notes.setdefault(jid, []).append(text)
        _stops[jid] = "note"
        _cut_stream(jid)
        if j.get("task_id"):
            await asyncio.to_thread(_cancel_task, j["task_id"], j.get("agent"))
        return f"📝 Note added to job #{jid}. Hermes stops what it's doing and starts again with it."
    # waiting, done, failed, interrupted: nothing runs now, so the note starts the next turn
    if st == "waiting" and j.get("task_id"):
        _drop_pending(app, j["task_id"])
        await asyncio.to_thread(_cancel_task, j["task_id"], j.get("agent"))
    ctx = j.get("ctx") or ((j.get("msg") or {}).get("contextId") if isinstance(j.get("msg"), dict) else None) \
        or chat_data.get("hermes_ctx")
    if ctx and chat_data is not None and j.get("source") == "chat":
        chat_data["hermes_ctx"] = ctx
    msg = _message(_note_prompt([text], j.get("text")), ctx)
    # saved as the job's request: a restart before it starts sends it (not the canceled task)
    jobs.update(jid, state="queued", task_id=None, msg=msg)
    app.create_task(_queued(app.bot, app, chat_id, chat_data, msg, job=jid, agent=j.get("agent")))
    if st == "waiting":
        return f"📝 Job #{jid} was waiting for you. That request is dropped; Hermes goes on with your note."
    return f"📝 Job #{jid} had ended ({st}). Hermes picks it up again with your note."


def _job_to_act_on(chat_id: int, arg: str = "") -> str | None:
    """The job a bare /hermes stop or note means: the one given, else this chat's running job,
    else its newest active one."""
    if arg:
        return arg.lstrip("#")
    act = [j for j in jobs.active() if int(j.get("chat_id") or 0) == chat_id]
    run = [j for j in act if j.get("state") == "running"]
    return (run or act or [{}])[0].get("id")


def _job_by_box(chat_id: int, message_id: int) -> str | None:
    """The job (running, or finished: the note picks it up again) whose progress box this is."""
    for j in jobs.all_jobs():
        if j.get("state") == "canceled":
            continue                    # a stopped job: a reply is a new request, not a note
        if j.get("progress_msg") == message_id and int(j.get("chat_id") or 0) == chat_id:
            return j["id"]
    return None


async def ask_note(bot, chat_id: int, app, jid: str) -> None:
    """📝 Add note: ask for the text with a reply box; the reply goes to add_note (on_reply)."""
    m = await bot.send_message(
        chat_id, f"📝 Note for job #{jid}: reply to this message with it.\n"
                 "Hermes stops what it's doing and starts again with your note.",
        reply_markup=ForceReply(selective=True, input_field_placeholder="Your note for Hermes"))
    reqs = app.bot_data.setdefault("hermes_note_req", {})
    reqs[f"{chat_id}:{m.message_id}"] = jid
    for k in list(reqs)[:-20]:
        reqs.pop(k, None)


async def retry_job(app, jid: str) -> str:
    j = jobs.get(jid)
    if not j:
        return "No such job."
    if j.get("state") in jobs.ACTIVE:
        return f"Job #{jid} is still {j.get('state')}."
    chat_id = int(j.get("chat_id") or OWNER_ID)
    msg = j.get("msg") if isinstance(j.get("msg"), dict) else {}
    text = _msg_text(msg) or j.get("text") or ""
    if not text:
        return "Nothing to send again."
    chat_data = _chat_data(app, chat_id)
    ctx = msg.get("contextId") or chat_data.get("hermes_ctx")
    _stops.pop(jid, None)
    _notes.pop(jid, None)
    # the job keeps its card: the retry edits it instead of posting a second one
    jobs.update(jid, state="queued", task_id=None, steps=[], result="", error="",
                started=None, finished=None)
    app.create_task(_queued(app.bot, app, chat_id, chat_data,
                            lambda: _message(text, ctx, quick=quick_ask(text, j.get("agent"))),
                            job=jid, agent=j.get("agent")))
    return f"🔁 Job #{jid} queued again."


def _chat_data(app, chat_id: int) -> dict:
    try:
        return app.chat_data[chat_id]       # PTB's per-chat dict (made on first use)
    except Exception:  # noqa: BLE001
        return {}


def _resume_plan(active: list[dict], now: float) -> list[tuple[dict, str]]:
    """What to do with each unfinished job after a restart: attach (the kagent task exists:
    watch it, or show its approval again), requeue (never started: send it now), or drop
    (too old, an alert, or it was mid-send so resending could run it twice)."""
    plan = []
    for j in active:
        st, age = j.get("state"), now - (j.get("updated") or j.get("created") or 0)
        msg = j.get("msg") if isinstance(j.get("msg"), dict) else {}
        if age > RESUME_MAX:
            plan.append((j, "drop"))
        elif j.get("task_id") and st in ("running", "waiting"):
            plan.append((j, "attach"))
        elif st == "queued" and isinstance(j.get("next_msg"), dict):
            plan.append((j, "replay"))      # your answer / ✅ that hadn't gone out yet: send it now
        elif st == "queued" and j.get("source") == "chat" and _msg_text(msg):
            plan.append((j, "requeue"))
        else:
            plan.append((j, "drop"))
    return plan


# Jobs this run of the bot has taken up itself: resume_jobs, also when tried again, leaves them alone.
_taken: set[str] = set()
_resume_notes: list[tuple[str, bool]] = []      # its messages not sent yet: (text, silent)


async def resume_jobs(app) -> bool:
    """At start-up: carry on with the jobs the last run of the bot left unfinished. Safe to run
    again: False = something failed (a job file, the message), and only that is done next time."""
    if not URL:
        return True
    # a job that waited for you past the buttons' life ends now, so no stale ✅ request comes back
    await asyncio.to_thread(_expire_waiting)
    plan = await asyncio.to_thread(_resume_plan, jobs.active(), time.time())
    picked, dropped, ok = [], [], True
    for j, how in plan:
        jid, chat_id = j["id"], int(j.get("chat_id") or OWNER_ID)
        if jid in _taken:
            continue
        if how != "drop":
            _taken.add(jid)
        chat_data = _chat_data(app, chat_id) if j.get("source") == "chat" else {}
        if how == "attach":
            task_id = j.get("task_id") or (j.get("msg") or {}).get("taskId")
            picked.append(jid)
            app.create_task(_queued(app.bot, app, chat_id, chat_data, None, job=jid,
                                    agent=j.get("agent"), attach=task_id))
        elif how == "replay":
            picked.append(jid)
            app.create_task(_queued(app.bot, app, chat_id, chat_data, j["next_msg"], job=jid,
                                    agent=j.get("agent")))
        elif how == "requeue":
            msg = j["msg"]
            picked.append(jid)
            app.create_task(_queued(app.bot, app, chat_id, chat_data,
                                    lambda m=msg: _message(_msg_text(m), m.get("contextId"),
                                                           quick=_was_quick(m)),
                                    job=jid, agent=j.get("agent")))
        else:
            try:
                jobs.update(jid, state="interrupted", error="the bot restarted while it ran")
            except OSError as e:
                print(f"[hermes] job file: {e}")
                ok = False
                continue
            dropped.append(j)
    lines = ["♻️ The bot restarted."]
    if picked:
        lines.append("Picking up Hermes jobs: " + ", ".join(f"#{x}" for x in picked)
                     + ". You'll get the results here.")
    if dropped:
        lines.append("Couldn't pick up: " + ", ".join(f"#{j['id']}" for j in dropped)
                     + ". Tap 🔁 Retry in /hermes jobs to send them again.")
    if picked or dropped:
        _resume_notes.append(("\n".join(lines), not dropped))
    while _resume_notes:
        text, silent = _resume_notes[0]
        try:
            await app.bot.send_message(OWNER_ID, text, disable_notification=silent)
        except TelegramError as e:
            print(f"[hermes] resume message failed: {e}")
            return False
        _resume_notes.pop(0)
    return ok


async def _resume_job(context: ContextTypes.DEFAULT_TYPE) -> bool:
    try:
        return await resume_jobs(context.application)
    except Exception as e:  # noqa: BLE001
        print(f"[hermes] resuming jobs failed: {type(e).__name__}: {e}")
        return False


# =============================================================
# 🚨 Proactive mode: Hermes jumps on problems
# =============================================================
_recent: dict[str, float] = {}      # problem key → last time Hermes was sent in
_streak: dict[str, int] = {}        # sustained-condition counters
_restarts: dict[str, int] = {}      # container → last RestartCount
_oom: set[str] = set()
_busy = asyncio.Lock()              # one automatic investigation at a time (one GPU on the PC)


def _load_json(path: str, default):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return default


def enabled(kind: str) -> bool:
    """On unless switched off in /alerts, and not while alerts are snoozed."""
    if not (WATCH and URL and OWNER_ID):
        return False
    prefs = _load_json(SUBS_FILE, {}).get(str(OWNER_ID), {})
    if not prefs.get(kind, True):
        return False
    return _load_json(SNOOZE_FILE, {}).get(str(OWNER_ID), 0) <= time.time()


def _sh(cmd: str, timeout: int = 10) -> str:
    try:
        r = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout)
        return (r.stdout or "").strip()
    except Exception:  # noqa: BLE001
        return ""


def _msh(cmd: str, timeout: int = 10) -> str:
    """_sh where the media drives are (the media PC when MEDIA_HOST is set)."""
    import media_host
    return _sh(media_host.wrap(cmd), timeout)


def _on_drives(path: str) -> bool:
    return path.startswith(("/storage", "/mnt"))


# The health watch runs every minute, so it reads the kernel's own files instead of starting
# programs (vcgencmd, df): on a Pi 4 each started program costs more CPU than the reading itself.
_SYS_TEMP = "/sys/class/thermal/thermal_zone0/temp"
_THROTTLED_GLOBS = ("/sys/devices/platform/soc/soc:firmware/get_throttled",
                    "/sys/devices/platform/*/*firmware*/get_throttled",
                    "/sys/devices/platform/*firmware*/get_throttled")
_throttled_file: str | None = None
_throttled_looked = False
_has_vcgencmd: bool | None = None
_statvfs_busy: set[str] = set()     # paths whose last read hasn't returned (a drive not answering)


def _read_sys(path: str) -> str | None:
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return None


def _vcgencmd(arg: str) -> str:
    """vcgencmd, only when the kernel file isn't there; never started again once it's missing."""
    global _has_vcgencmd
    if _has_vcgencmd is None:
        _has_vcgencmd = shutil.which("vcgencmd") is not None
    return _sh(f"vcgencmd {arg} 2>/dev/null", 5) if _has_vcgencmd else ""


def _temp_c() -> float | None:
    raw = _read_sys(_SYS_TEMP)
    try:
        if raw:
            return int(raw) / 1000
        out = _vcgencmd("measure_temp")
        if "temp=" in out:
            return float(out.split("=")[1].split("'")[0])
    except (ValueError, IndexError):
        pass
    return None


def _throttled_path() -> str | None:
    """The firmware's get_throttled file (the same bits as `vcgencmd get_throttled`), found once."""
    global _throttled_file, _throttled_looked
    if not _throttled_looked:
        _throttled_looked = True
        import glob
        for pattern in _THROTTLED_GLOBS:
            hits = sorted(glob.glob(pattern))
            if hits:
                _throttled_file = hits[0]
                break
    return _throttled_file


def _throttled_now() -> int:
    path = _throttled_path()
    raw = _read_sys(path) if path else None
    try:
        if raw is not None:
            return int(raw, 16) & 0xF                  # bits 0-3: happening right now
        return int(_vcgencmd("get_throttled").split("=")[1], 16) & 0xF
    except (ValueError, IndexError):
        return 0


def _local_disk_pct(path: str, timeout: float = 5.0) -> float | None:
    """df's Use% (used / (used + available), rounded up) from statvfs, with df's time limit:
    a drive that doesn't answer gives None, and its stuck read isn't started again until it returns."""
    if path in _statvfs_busy:
        return None
    box: dict = {}

    def read() -> None:
        try:
            box["st"] = os.statvfs(path)
        except OSError:
            pass
        finally:
            _statvfs_busy.discard(path)

    _statvfs_busy.add(path)
    import threading
    t = threading.Thread(target=read, daemon=True, name=f"statvfs {path}")
    t.start()
    t.join(timeout)
    st = box.get("st")
    if st is None:
        return None
    used = (st.f_blocks - st.f_bfree) * st.f_frsize
    total = used + st.f_bavail * st.f_frsize
    if total <= 0:
        return None
    return float(-(-100 * used // total))       # rounded up, as df does


def _mem_avail_pct() -> float | None:
    info = {}
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                k, v = line.split(":", 1)
                info[k] = int(v.split()[0])
        return 100 * info["MemAvailable"] / info["MemTotal"]
    except Exception:  # noqa: BLE001
        return None


def _disk_pct(path: str) -> float | None:
    import media_host
    if not (_on_drives(path) and media_host.remote()):
        return _local_disk_pct(path)
    cmd = f"timeout 5 df -P {shlex.quote(path)} 2>/dev/null | tail -n 1"      # drives on the media PC
    out = _msh(cmd, 12).split()
    try:
        return float(out[4].rstrip("%"))
    except Exception:  # noqa: BLE001
        return None


def _containers() -> list[tuple[str, int, bool, str]]:
    """(name, restart count, OOM-killed, status) for every container.
    From the snapshot autodiag shares (Docker socket on the Pi), not a fresh `docker inspect`."""
    import autodiag
    try:
        cs = autodiag.inspect_all()
    except RuntimeError:
        return []
    rows = []
    for c in cs:
        st = c.get("State") or {}
        try:
            rows.append((str(c.get("Name", "")).lstrip("/"), int(c.get("RestartCount") or 0),
                         bool(st.get("OOMKilled")), str(st.get("Status", ""))))
        except (TypeError, ValueError):
            continue
    return rows


def _snapshot() -> str:
    load1 = os.getloadavg()[0]
    mem = _mem_avail_pct()
    temp = _temp_c()
    lines = [f"load {load1:.2f} on {os.cpu_count()} cores",
             f"RAM available {mem:.0f}%" if mem is not None else "RAM: ?",
             f"temperature {temp:.1f}°C" if temp is not None else "temperature: ?",
             f"throttled now: {hex(_throttled_now())}"]
    for p in DISK_PATHS:
        pct = _disk_pct(p)
        lines.append(f"disk {p}: {pct:.0f}% used" if pct is not None else f"disk {p}: NOT READABLE")
    bad = [f"{n} ({st}, restarts {rc}{', OOM' if oom else ''})"
           for n, rc, oom, st in _containers() if st != "running" or oom]
    lines.append("containers not running / OOM: " + (", ".join(bad) if bad else "none"))
    return "\n".join(lines)


def _mergerfs_branches() -> str:
    """Each mergerfs pool with its branches and how full each branch is."""
    out = []
    mounts = _msh("cat /proc/mounts", 8)
    pools = [ln.split()[1] for ln in mounts.splitlines()
             if len(ln.split()) > 2 and " fuse.mergerfs " in ln]
    for pool in pools[:6]:
        src = _msh(f"getfattr -n user.mergerfs.srcmounts --only-values {shlex.quote(pool)}/.mergerfs 2>/dev/null", 5)
        out.append(f"{pool}: branches={src or '?'}")
        for b in [x for x in (src or "").replace(":", " ").split() if x.startswith("/")][:8]:
            out.append("  " + (_msh(f"timeout 5 df -h --output=pcent,avail,target {shlex.quote(b)} 2>&1 | tail -n 1", 6)
                               or f"{b}: unreadable"))
    return "\n".join(out)


def _io_pressure() -> str:
    """I/O pressure, MB/s and busy % per disk over 2 seconds, and processes stuck on disk."""
    def stats():
        d = {}
        raw = _msh("cat /proc/diskstats", 8)
        for ln in raw.splitlines():
            x = ln.split()
            if len(x) > 12 and re.fullmatch(r"sd[a-z]+|nvme\d+n\d+|mmcblk\d+", x[2]):
                try:
                    d[x[2]] = (int(x[5]), int(x[9]), int(x[12]))
                except (ValueError, IndexError):
                    pass
        return d

    a = stats()
    time.sleep(2)
    b = stats()
    lines = []
    pressure = _msh("cat /proc/pressure/io", 8)
    if pressure:
        lines.append("pressure: " + " | ".join(pressure.split("\n")[:2]))
    for dev in sorted(b):
        if dev in a:
            rd = (b[dev][0] - a[dev][0]) * 512 / 2 / 1e6
            wr = (b[dev][1] - a[dev][1]) * 512 / 2 / 1e6
            busy = min(100.0, (b[dev][2] - a[dev][2]) / 20)
            lines.append(f"{dev}: read {rd:.1f} MB/s, write {wr:.1f} MB/s, busy {busy:.0f}%")
    dstate = _msh("ps -eo state,pid,comm,wchan:20 | awk '$1==\"D\"' | head -n 10", 5)
    lines.append("stuck on disk (D state): " + (dstate or "none"))
    return "\n".join(lines)


def _stream_state() -> str:
    """What /stream sees: each viewer (quality, direct or converting), and whether priority is on."""
    try:
        import streamguard as sg
        streams, err = sg._streams()
        lines = [sg._line(st) for st in streams] or ["nobody is watching"]
        if err:
            lines.append(f"(couldn't ask: {err})")
        try:
            if not sg._local_qbit():
                raise LookupError("no qBittorrent on the Pi")
            lines.append(f"qBittorrent slow mode: {'on' if sg._slow_mode_on() else 'off'}"
                         f", qBittorrent upload {sg._qbit_up_mbps() or 0:.1f} Mbit/s"
                         f" of {sg.UPLOAD_MBPS} Mbit/s internet upload")
        except Exception:  # noqa: BLE001
            pass
        return re.sub(r"<[^>]+>", "", "\n".join(lines))
    except Exception as e:  # noqa: BLE001
        return f"(stream info unavailable: {type(e).__name__})"


def _full_path(facts: str) -> str | None:
    """The mount the alert says is full, if it's a safe path to run du on."""
    m = re.search(r"(/(?:storage|mnt)(?:/[A-Za-z0-9._ -]+)*)", facts or "")
    if not m:
        return None
    path = m.group(1).rstrip(" .")
    import media_host
    return path if ".." not in path and media_host.isdir(path) else None


def _evidence(kind: str, facts: str) -> str:
    """Collect the data for this kind of problem on the Pi itself, so the small model only has
    to read and explain it (it's unreliable at choosing checks on its own)."""
    parts = [("snapshot", _snapshot())]
    if kind in ("hermes_load", "hermes_stream"):
        parts.append(("top processes", _sh("top -bn1 -o %CPU | head -n 17", 10)))
        import media_host
        for where, argv in media_host.hosts():
            dk = " ".join(shlex.quote(a) for a in argv)
            parts.append((f"docker stats ({where})", _sh(f"{dk} stats --no-stream --format "
                                                         "'{{.Name}} cpu={{.CPUPerc}} mem={{.MemUsage}}'", 25)))
    if kind == "hermes_storage":
        parts.append(("df", _sh("timeout 8 df -h -x tmpfs -x devtmpfs -x overlay 2>&1", 10)))
        import media_host
        if media_host.remote():
            parts.append(("df (media PC)", _msh("timeout 8 df -h -x tmpfs -x devtmpfs -x overlay 2>&1", 15)))
        parts.append(("mounts", _sh("findmnt -rn -t fuse.mergerfs,ntfs,ntfs3,fuseblk,ext4 "
                                    "-o TARGET,SOURCE,FSTYPE,OPTIONS 2>&1 | head -n 20", 10)))
        parts.append(("kernel log 48h (disks/usb/filesystems)", _sh(
            "(journalctl -k --since -48h --no-pager 2>/dev/null || dmesg 2>/dev/null) | grep -iE "
            "'i/o error|buffer i/o|ext4-fs error|xfs|btrfs|ntfs|remount.*read-only|read-only file system|"
            "usb disconnect|uas|reset .*usb|mergerfs|fuse|under-voltage|voltage' | tail -n 20", 15)))
        parts.append(("drives", _sh("lsblk -o NAME,SIZE,TYPE,FSTYPE,MOUNTPOINTS,MODEL,STATE,TRAN 2>&1 | head -n 30", 10)))
        parts.append(("inodes", _sh("timeout 8 df -i -x tmpfs -x devtmpfs -x overlay -x fuse.mergerfs 2>&1", 10)))
        parts.append(("mergerfs branches", _mergerfs_branches()))
        parts.append(("fstab entries not mounted", _sh(
            "awk '$1 !~ /^#/ && $2 ~ /^\\// && $3 != \"swap\" {print $2}' /etc/fstab | "
            "while read m; do mountpoint -q \"$m\" || echo \"NOT MOUNTED: $m\"; done", 10) or "all mounted"))
        full = _full_path(facts)
        if full:
            parts.append((f"biggest folders in {full}", _sh(
                f"timeout 60 nice -n 19 ionice -c3 du -xh --max-depth=1 {shlex.quote(full)} 2>/dev/null "
                "| sort -h | tail -n 12", 70)))
    if kind in ("hermes_storage", "hermes_stream"):
        parts.append(("disk I/O", _io_pressure()))
    if kind == "hermes_stream":
        parts.append(("streams and stream priority", _stream_state()))
    if kind in ("hermes_crash", "hermes_stream"):
        known = {n for n, *_ in _containers()}
        named = [n for n in known if n in facts][:2]
        if kind == "hermes_stream" and "VPN" in facts:
            named = ["gluetun"]
        import media_host
        for n in named:
            dk = media_host.docker_sh(n)
            parts.append((f"docker logs {n} (last 30)", _sh(f"{dk} logs --tail 30 {n} 2>&1", 20)))
            parts.append((f"docker inspect {n}", _sh(
                f"{dk} inspect --format 'status={{{{.State.Status}}}} exit={{{{.State.ExitCode}}}} "
                f"oom={{{{.State.OOMKilled}}}} restarts={{{{.RestartCount}}}} error={{{{.State.Error}}}}' {n}", 10)))
    out = []
    for title, text in parts:
        if text:
            out.append(f"--- {title} ---\n{text[-1800:]}")
    return "\n".join(out)[:9000]


# Plex and Jellyfin both match Show/[Season N/]... SxxEyy (any case); the season folder is optional.
_SHOW_RE = re.compile(r"(?:^|/)[^/]+/(?:(?:Season \d{1,3}|S\d{1,3}|Specials)/)?[^/]*\bS\d{1,3}E\d{1,3}\b[^/]*\.[A-Za-z0-9]{2,4}$",
                      re.I)
_MOVIE_RE = re.compile(r"(?:^|/)(?P<title>[^/]+ \(\d{4}\))/(?P=title)(?: - [^/]+)?\.[A-Za-z0-9]{2,4}$")
_VIDEO = (".mkv", ".mp4", ".avi", ".m4v", ".ts", ".mov", ".wmv")


def naming_verdict(names: list[str], movie: bool) -> tuple[list[str], list[str]]:
    """(ok, bad) video files by Plex/Jellyfin naming rules. Subtitles etc. are ignored."""
    rx = _MOVIE_RE if movie else _SHOW_RE
    ok, bad = [], []
    for n in names:
        if not n.lower().endswith(_VIDEO):
            continue
        (ok if rx.search(n.replace("\\", "/")) else bad).append(n)
    return ok, bad


def _sustained(key: str, bad: bool) -> bool:
    _streak[key] = _streak.get(key, 0) + 1 if bad else 0
    return _streak[key] == SUSTAIN          # fire once when it becomes sustained


def _grafana_sends_numbers() -> bool:
    """Grafana's alert rules send load, RAM, heat and disk use (grafana_alerts.py), so the
    watch skips those checks; under-voltage, container crashes and OOM kills stay here."""
    try:
        import grafana_alerts
        return grafana_alerts.active()
    except Exception:  # noqa: BLE001 — when unsure, keep watching
        return False


def _check() -> list[tuple[str, str, str]]:
    """Problems as (alert kind, key, facts)."""
    found = []
    by_grafana = _grafana_sends_numbers()
    if not by_grafana:
        cores = os.cpu_count() or 4
        load1, load5, _ = os.getloadavg()
        if _sustained("load", load1 > cores * LOAD_FACTOR):
            found.append(("hermes_load", "load",
                          f"CPU load has stayed high: {load1:.2f} (5-min {load5:.2f}) on {cores} cores."))
        mem = _mem_avail_pct()
        if mem is not None and _sustained("mem", mem < MEM_MIN_PCT):
            found.append(("hermes_load", "mem", f"RAM is almost gone: only {mem:.0f}% available."))
        temp = _temp_c()
        if temp is not None and _sustained("temp", temp > TEMP_MAX):
            found.append(("hermes_load", "temp", f"The Pi is hot: {temp:.1f}°C (limit {TEMP_MAX:.0f}°C)."))
    thr = _throttled_now()
    if _sustained("throttle", thr != 0):
        what = ", ".join(w for b, w in ((1, "under-voltage"), (2, "CPU frequency capped"),
                                        (4, "throttled"), (8, "soft temperature limit")) if thr & b)
        found.append(("hermes_load", "throttle", f"The Pi reports {what} right now (get_throttled {hex(thr)})."))
    import media_host
    # disk use comes from Grafana then; a drive that stops answering is 🩺 auto-diagnose's
    for p in ([] if by_grafana else DISK_PATHS):
        if not (media_host.isdir(p) if _on_drives(p) else os.path.exists(p)):
            continue
        pct = _disk_pct(p)
        if pct is None:
            if _sustained(f"diskread:{p}", True):
                found.append(("hermes_storage", f"diskread:{p}", f"{p} can't be read (df timed out or failed)."))
        else:
            _sustained(f"diskread:{p}", False)
            if pct >= DISK_MAX:
                found.append(("hermes_storage", f"disk:{p}", f"{p} is {pct:.0f}% full (limit {DISK_MAX:.0f}%)."))
    for name, rc, oom, st in _containers():
        prev = _restarts.get(name)
        _restarts[name] = rc
        if oom and name not in _oom:
            _oom.add(name)
            found.append(("hermes_crash", f"oom:{name}", f"Container {name} was killed for running out of memory (OOMKilled), status {st}."))
        elif not oom:
            _oom.discard(name)
        if prev is not None and rc > prev:
            found.append(("hermes_crash", f"restart:{name}",
                          f"Container {name} crashed and restarted ({rc - prev} time(s) since the last check, {rc} in total), status {st}."))
    return found


def replace_mode() -> bool:
    """/alerts → '🤖 Hermes replaces plain alerts' (on by default)."""
    prefs = _load_json(SUBS_FILE, {}).get(str(OWNER_ID), {})
    return bool(prefs.get("hermes_replace", True))


async def take_over(app, kind: str, facts: str, key: str, fallback_text: str,
                    fallback_kb=None, parse_mode: str | None = "HTML") -> bool:
    """Call before sending a plain alert to the owner.

    True  → Hermes took it: it reports instead (the alert's buttons ride along), and if Hermes
            fails midway the plain alert is sent after all. The caller must NOT send it.
    False → send the plain alert as usual (then call notify_problem).
    """
    if not (replace_mode() and enabled(kind)):
        return False
    if time.time() - _recent.get(key, 0) < COOLDOWN:
        return False
    if _busy.locked():
        return False                # Hermes is busy with another alert → plain alert now, no queue
    if not await asyncio.to_thread(is_up):
        return False                # PC off → plain alert
    _recent[key] = time.time()
    if _alert_log:      # the caller records its own source; this counts the hand-off for Hermes
        _alert_log.note("hermes", facts, kind)
    app.create_task(_investigate(app, kind, facts, (fallback_text, fallback_kb, parse_mode)))
    return True


def notify_problem(app, kind: str, facts: str, key: str | None = None) -> None:
    """Other modules call this when they raise an alert, so Hermes can jump in.

    Safe to call from anywhere: does nothing if Hermes is off, the kind is switched off
    in /alerts, the same problem was sent in recently, or the PC is unreachable.
    """
    if not enabled(kind):
        return
    key = key or f"{kind}:{facts.splitlines()[0][:80] if facts else ''}"
    if time.time() - _recent.get(key, 0) < COOLDOWN:
        return
    _recent[key] = time.time()
    if _alert_log:
        _alert_log.note('hermes', facts, kind)
    app.create_task(_investigate(app, kind, facts))


async def _send_fallback(app, fallback) -> None:
    text, kb, mode = fallback
    try:
        await app.bot.send_message(OWNER_ID, text, parse_mode=mode, reply_markup=kb,
                                   disable_web_page_preview=True)
    except TelegramError as e:
        print(f"[hermes] fallback alert failed: {e}")


async def _investigate(app, kind: str, facts: str, fallback=None) -> None:
    if fallback and (_busy.locked() or _chat_busy(OWNER_ID)):
        await _send_fallback(app, fallback)   # Hermes is busy (another alert or your request): don't wait
        return
    async with _busy:
        try:
            ok = await _investigate_one(app, kind, facts, fallback)
        except Exception as e:  # noqa: BLE001
            print(f"[hermes] investigation failed: {type(e).__name__}: {e}")
            ok = False
        if not ok and fallback:
            await _send_fallback(app, fallback)


async def _investigate_one(app, kind: str, facts: str, fallback=None) -> bool:
    """True if Hermes delivered a report (or an approval request). Alerts always go to the ops
    agent (HERMES_AGENT), whichever one /hermes status points at."""
    if not await asyncio.to_thread(is_up, AGENT):
        return False                # PC off: the normal alert goes out instead
    label = ALERT_KINDS.get(kind, kind)
    if kind == "hermes_media":
        prompt = ("AUTOMATIC EVENT from the Pi, nobody typed this.\n" + facts + "\n\n"
                  "The bot already checked every name against the Plex/Jellyfin rules (shows: "
                  "'Show/Season 01/Show - S01E01 - Title.ext', movies: 'Movie (Year)/Movie (Year).ext'); "
                  "the VERDICT above is authoritative, don't re-judge it and don't invent episode titles. "
                  "Tell the owner in 1-3 short lines: ✅ Plex and Jellyfin will pick it up, or which files won't "
                  "and why, and that he can fix them with /rename. Don't call tools.")
        await _say(app.bot, OWNER_ID, f"🏷 Hermes is checking: {label}")
        return await _queued(app.bot, app, OWNER_ID, {}, _message(prompt, None), quiet=bool(fallback),
                             timeout=ALERT_TIMEOUT if fallback else None, agent=AGENT)
    evidence = await asyncio.to_thread(_evidence, kind, facts)
    prompt = ("AUTOMATIC ALERT from the Pi's monitor, nobody typed this. "
              f"Problem type: {label}.\nWhat triggered it:\n{facts}\n\n"
              f"Data the bot already collected on the Pi just now:\n{evidence}\n\n"
              "Read the data above (you don't need to re-run these checks). Tell the owner in 2-5 short lines: "
              "what is wrong, the most likely cause quoting the exact line that shows it, and what you "
              "suggest. If a fix is needed, don't run it yet: end by asking the owner what he wants (e.g. "
              "restart sonarr, leave it, or look deeper). He answers by replying to your message; only "
              "then call ssh_run with that single command (docker needs no sudo), which he approves. "
              "Never restart all containers at once. Only quote numbers that are in the data above.")
    kb = fallback[1] if fallback else None          # keep the alert's own buttons
    await _say(app.bot, OWNER_ID, f"🚨 Hermes is looking into: {label}", facts, kb)
    # Alert replies have their own context, tracked by message ID.
    return await _queued(app.bot, app, OWNER_ID, {}, _message(prompt, None), quiet=bool(fallback),
                         timeout=ALERT_TIMEOUT if fallback else None, agent=AGENT)


async def watch_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    if not (WATCH and URL and OWNER_ID):
        return
    try:
        problems = await asyncio.to_thread(_check)
    except Exception as e:  # noqa: BLE001
        print(f"[hermes] watch failed: {type(e).__name__}: {e}")
        return
    for kind, key, facts in problems:
        notify_problem(context.application, kind, facts, key)


def register(app) -> None:
    app.add_handler(CommandHandler("hermes", hermes_cmd))
    app.add_handler(CallbackQueryHandler(on_button, pattern=r"^hm:"))
    # replies to Hermes's messages go to Hermes, before any other text handler
    app.add_handler(MessageHandler(filters.REPLY & filters.TEXT & ~filters.COMMAND, on_reply), group=-4)
    if app.job_queue and TRASH_DAYS > 0:
        app.job_queue.run_repeating(purge_job, interval=6 * 3600, first=600, name="hermes_trash")
    if URL and app.job_queue:
        freezeguard.run_at_start(app.job_queue, _resume_job, when=15, name="hermes_resume")
    if WATCH and URL and app.job_queue:
        app.job_queue.run_repeating(watch_job, interval=WATCH_SECONDS, first=90, name="hermes_watch")
    print(f"✅ /hermes registered  (url={URL or 'not set'}, agent={current_agent()}, "
          f"watch={'on' if WATCH and URL else 'off'})")
