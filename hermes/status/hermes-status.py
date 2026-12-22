#!/usr/bin/env python3
"""hermes-status: a tiny read-only HTTP endpoint on the PC that tells the Pi's bot whether Hermes's
cluster is really up (for /hermes status in Telegram).

GET /status -> JSON:
  {"time": ..., "cluster": {"ok": bool, "error": str},
   "nodes": [{"name", "ready"}],
   "agents": [{"name", "ready", "reason"}],
   "pods": {"<namespace>": {"ready": n, "total": n, "bad": ["<pod>: <reason>", ...]}},
   "argocd": {"app": "hermes", "sync", "health", "revision", "phase", "message"}}

Only names and states leave the PC: no specs, env, logs or secrets. It runs `kubectl get` with the
user's kubeconfig (minikube), caches the answer for CACHE seconds, and never changes anything.
Installed by hermes/wsl/setup.sh (Windows/WSL) and hermes/install.sh (Pop!_OS) as the user unit
hermes-status.service; the firewall lets only the Pi in.

Usage: hermes-status.py [--address 192.168.1.2] [--port 8084]
"""
import argparse
import json
import os
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

KUBECTL = os.environ.get("KUBECTL", os.path.expanduser("~/.local/bin/kubectl"))
NAMESPACES = ("kagent", "hermes-tools", "argocd")
ARGO_APP = os.environ.get("HERMES_ARGO_APP", "hermes")
CACHE = 15          # seconds; /hermes status pressed twice doesn't run kubectl twice
TIMEOUT = 8         # per kubectl call

_lock = threading.Lock()
_cache: dict = {"at": 0.0, "body": b""}


def _kubectl(*args: str) -> dict:
    """kubectl get ... -o json; raises RuntimeError with a short reason."""
    try:
        p = subprocess.run([KUBECTL, *args, "-o", "json", f"--request-timeout={TIMEOUT}s"],
                           capture_output=True, text=True, timeout=TIMEOUT + 4)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise RuntimeError(type(e).__name__) from e
    if p.returncode != 0:
        raise RuntimeError((p.stderr.strip().splitlines() or ["kubectl failed"])[-1][:200])
    return json.loads(p.stdout or "{}")


def _cond(obj: dict, kind: str = "Ready") -> dict:
    return next((c for c in (obj.get("status") or {}).get("conditions") or [] if c.get("type") == kind), {})


def _pod_problem(p: dict) -> str:
    """Why a pod isn't ready, in a few words ("" when it is)."""
    st = p.get("status") or {}
    phase = st.get("phase", "?")
    if phase == "Succeeded":
        return ""
    for c in st.get("containerStatuses") or []:
        if c.get("ready"):
            continue
        waiting = (c.get("state") or {}).get("waiting") or {}
        term = (c.get("state") or {}).get("terminated") or {}
        why = waiting.get("reason") or term.get("reason") or "not ready"
        return f"{why} (restarts {c.get('restartCount', 0)})"
    if phase != "Running":
        return phase
    return "" if _cond(p).get("status") == "True" else "not ready"


# kagent's Agent kind is in api.kagent.dev (our manifests); older kagent used kagent.dev.
AGENT_KINDS = ("agents.api.kagent.dev", "agents.kagent.dev")


def _agents() -> dict:
    err = None
    for kind in AGENT_KINDS:
        try:
            return _kubectl("get", kind, "-n", "kagent")
        except RuntimeError as e:
            err = err or e
    raise err


def collect() -> dict:
    out: dict = {"time": int(time.time()), "cluster": {"ok": False, "error": ""}}
    try:
        nodes = _kubectl("get", "nodes")
    except RuntimeError as e:
        out["cluster"]["error"] = str(e)       # minikube stopped / API not answering: nothing else works
        return out
    out["cluster"]["ok"] = True
    out["nodes"] = [{"name": n["metadata"]["name"], "ready": _cond(n).get("status") == "True"}
                    for n in nodes.get("items") or []]
    try:
        ags = _agents()
        out["agents"] = [{"name": a["metadata"]["name"], "ready": _cond(a).get("status") == "True",
                          "reason": (_cond(a).get("reason") or "")[:60]} for a in ags.get("items") or []]
    except RuntimeError as e:
        out["agents_error"] = str(e)
    pods: dict = {}
    for ns in NAMESPACES:
        try:
            items = _kubectl("get", "pods", "-n", ns).get("items") or []
        except RuntimeError as e:
            pods[ns] = {"error": str(e)}
            continue
        items = [p for p in items if (p.get("status") or {}).get("phase") != "Succeeded"]
        bad = [f"{p['metadata']['name']}: {why}" for p in items if (why := _pod_problem(p))]
        pods[ns] = {"ready": len(items) - len(bad), "total": len(items), "bad": bad[:5]}
    out["pods"] = pods
    try:
        app = _kubectl("get", "applications.argoproj.io", ARGO_APP, "-n", "argocd")
        st = app.get("status") or {}
        op = st.get("operationState") or {}
        out["argocd"] = {"app": ARGO_APP, "sync": (st.get("sync") or {}).get("status", "?"),
                         "health": (st.get("health") or {}).get("status", "?"),
                         "revision": ((st.get("sync") or {}).get("revision") or "")[:7],
                         "phase": op.get("phase", ""), "finished": op.get("finishedAt", ""),
                         "message": (op.get("message") or "")[:160] if op.get("phase") not in ("", "Succeeded") else ""}
    except RuntimeError as e:
        out["argocd"] = {"app": ARGO_APP, "error": str(e)}
    return out


def _body() -> bytes:
    with _lock:
        if time.time() - _cache["at"] > CACHE or not _cache["body"]:
            _cache["body"] = json.dumps(collect()).encode()
            _cache["at"] = time.time()
        return _cache["body"]


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        if self.path.split("?")[0] != "/status":
            self.send_error(404)
            return
        body = _body()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--address", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8084)
    a = ap.parse_args()
    ThreadingHTTPServer((a.address, a.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
