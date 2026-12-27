#!/usr/bin/env python3
"""hermes-health: is Hermes really up on the PC? Run by .github/workflows/hermes-health.yml on the PC's
own runner (hermes/ci/install-pc-runner.sh), never on GitHub's machines or the Pi.

Why: on 2026-12-11 minikube lost internet, the agent never came back after a sync, and nothing said so
for a day. Tests before a merge can't see that; only a look at the running cluster can.

    hermes-health.py                       scheduled check (hourly): quiet while healthy
    hermes-health.py --deploy <sha>        after a merge that changed hermes/: waits until Argo CD has
                                           synced that commit and Hermes is Ready, then times one question

What it reads: hermes-status on the PC (hermes/status/hermes-status.py: minikube, agents, pods,
Argo CD; names and states only) and one eval question (hermes/evals/questions.json, default
"who-are-you": no tools, so it's cheap) asked in a fresh conversation over A2A. It never changes
the cluster. Both addresses are WSL's own ports from hermes/wsl/setup.sh.

It fixes the model link itself: every hour it checks Ollama on Windows and the relay (two HTTP GETs),
and when one of them, or a question failing with "connection refused", shows a broken hop, it asks the
root helper hermes-heal (hermes/ci/hermes-heal.sh, over /run/hermes-heal.sock) to start Ollama,
restart the relay or restart the bridge redirect, waits, and checks again (and asks the question
again). Telegram hears about it only when the fix didn't work, with what was tried.

Down means: hermes-status not answering, minikube or its node not Ready, the ops agent not Ready,
kagent / hermes-tools pods not ready, Argo CD sync Unknown (often: no internet in minikube) or
health Degraded/Missing. A scheduled check looks again --tries times, --gap seconds apart, so a
rollout or a PC that just booted doesn't count as down.

Telegram (env TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID, the repo's secrets):
  🩺 once when Hermes goes down (and every --remind-hours while it stays down), ✅ when it's back,
  🚀 one line after each deploy with the answer time, 🐢 when the daily question is slower than --slow.
State (down since, last question, last 30 timings) is kept in --state, outside the checkout.
Exit code 1 when Hermes is down or the deploy check failed, so the run shows red on GitHub too.
Only the standard library is used.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
EVALS = HERE.parent / "evals"
CORE_NS = ("kagent", "hermes-tools")
KEEP = 30


def _load_evals():
    spec = importlib.util.spec_from_file_location("run_evals", EVALS / "run_evals.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------- reading the PC
def status(url: str, timeout: float = 15) -> dict | None:
    """hermes-status's JSON; None when it doesn't answer."""
    try:
        with urllib.request.urlopen(f"{url.rstrip('/')}/status", timeout=timeout) as r:
            data = json.loads(r.read().decode() or "{}")
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def problems(st: dict | None, agent: str = "hermes") -> list[str]:
    """Why Hermes can't answer, from hermes-status's JSON ([] = healthy). A second agent (coder)
    not being Ready, or Argo CD being a commit behind, doesn't count."""
    if st is None:
        return ["hermes-status isn't answering on the PC (hermes-status.service)"]
    cl = st.get("cluster") or {}
    if not cl.get("ok"):
        return [f"minikube isn't answering ({str(cl.get('error') or '?')[:120]})"]
    out = []
    nodes = st.get("nodes") or []
    if not nodes or not all(n.get("ready") for n in nodes):
        out.append("the minikube node isn't Ready")
    if st.get("agents_error"):
        out.append(f"can't read the agents ({str(st['agents_error'])[:100]})")
    else:
        a = next((x for x in st.get("agents") or [] if x.get("name") == agent), None)
        if a is None:
            out.append(f"the agent {agent} is missing")
        elif not a.get("ready"):
            out.append(f"the agent {agent} isn't Ready ({a.get('reason') or 'no reason given'})")
    for ns in CORE_NS:
        p = (st.get("pods") or {}).get(ns)
        if p is None:
            out.append(f"hermes-status didn't report the {ns} pods")
            continue
        if p.get("error"):
            out.append(f"can't read the {ns} pods ({str(p['error'])[:80]})")
        elif not p.get("total"):
            out.append(f"no pods in {ns}")
        elif p.get("ready") != p.get("total"):
            bad = "; ".join((p.get("bad") or [])[:2])
            out.append(f"{ns} pods {p.get('ready')}/{p.get('total')} ready" + (f": {bad}" if bad else ""))
    argo = st.get("argocd") or {}
    if not argo or argo.get("error"):
        out.append(f"can't read Argo CD's hermes app ({str(argo.get('error') or 'not reported')[:100]})")
    else:
        if argo.get("sync") == "Unknown":
            out.append("Argo CD can't compare with GitHub (sync Unknown: often no internet in minikube)")
        if argo.get("health") in ("Degraded", "Missing"):
            out.append(f"Argo CD says {argo.get('health')}")
    return out


def synced_to(st: dict | None, expect: str, compare) -> bool:
    """Argo CD is Synced + Healthy on `expect` or a later commit of main."""
    argo = (st or {}).get("argocd") or {}
    if argo.get("sync") != "Synced" or argo.get("health") != "Healthy":
        return False
    rev = str(argo.get("revision") or "")
    if not rev or not expect:
        return False
    if expect.startswith(rev) or rev.startswith(expect):
        return True
    return compare(expect, rev)


def github_compare(expect: str, rev: str) -> bool:
    """Is rev at or after expect on main? GitHub's compare API with the job's read-only token."""
    repo, token = os.environ.get("GITHUB_REPOSITORY", ""), os.environ.get("GITHUB_TOKEN", "")
    if not (repo and token):
        return False
    api = os.environ.get("GITHUB_API_URL", "https://api.github.com")
    req = urllib.request.Request(
        f"{api}/repos/{repo}/compare/{urllib.parse.quote(expect)}...{urllib.parse.quote(rev)}",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read().decode()).get("status") in ("ahead", "identical")
    except (OSError, ValueError):
        return False


# ---------------------------------------------------------------- when the model can't be reached
# "llm error ... connection refused" means kagent couldn't reach Ollama at host.minikube.internal:11434
# (00-ollama-bridge.yaml). In WSL that's the minikube bridge -> iptables REDIRECT -> the relay
# (hermes/wsl/ollama-relay.sh, user unit hermes-ollama-relay) -> Ollama on Windows at WSL's gateway.
# Look at each hop from here so the alert says which one is broken (2026-12-15: down for days as
# "503 Service Unavailable: connection refused", nothing more).
LLM_DOWN = ("connection refused", "503 service unavailable", "no route to host", "llm error")


def _answers(url: str, timeout: float = 4) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return b"version" in r.read(2000)
    except (OSError, ValueError):
        return False


def _gateway(route: str = "/proc/net/route") -> str:
    """WSL's default gateway (Windows on its NAT switch), from the kernel's table: no ip/iproute2 needed."""
    try:
        for line in Path(route).read_text().splitlines()[1:]:
            f = line.split()
            if len(f) > 2 and f[1] == "00000000" and f[2] != "00000000":
                return ".".join(str(int(f[2][i:i + 2], 16)) for i in (6, 4, 2, 0))
    except (OSError, ValueError):
        pass
    return ""


def _is_wsl() -> bool:
    try:
        return "microsoft" in Path("/proc/version").read_text().lower()
    except OSError:
        return False


def model_hops(answers=_answers, gateway=_gateway, wsl=_is_wsl) -> tuple[str, list[str]]:
    """The first hop to Ollama that WSL can see is broken: ("ollama" | "relay" | "host", alert lines),
    or ("", []) when every hop it can reach answers. Cheap (two HTTP GETs), so it runs every hour.
    The bridge redirect can't be seen from here: only a failed question points at it."""
    bridge = os.environ.get("HERMES_OLLAMA_BRIDGE", "192.168.49.1")
    if not wsl():
        if answers(f"http://{bridge}:11434/api/version"):
            return "", []
        return "host", [f"Ollama doesn't answer on {bridge}:11434 (the minikube bridge): "
                        "sudo systemctl restart ollama, and check OLLAMA_HOST=0.0.0.0 in its unit"]
    # the relay answering /api/version means Ollama answered through it: the whole visible path works
    if answers(f"http://{bridge}:{os.environ.get('HERMES_OLLAMA_RELAY_PORT', '11435')}/api/version"):
        return "", []
    gw = gateway()
    if not (gw and answers(f"http://{gw}:11434/api/version")):
        return "ollama", [f"Ollama on Windows doesn't answer at WSL's gateway ({gw or 'unknown'}:11434): on "
                          "Windows run Start-ScheduledTask 'Hermes Ollama' (or re-run hermes/wsl/install.ps1: it "
                          "sets OLLAMA_HOST=0.0.0.0:11434 and the firewall rule for WSL). The relay waits for it"]
    return "relay", ["Ollama on Windows answers, but the relay in WSL doesn't: systemctl --user restart "
                     "hermes-ollama-relay (logs: journalctl --user -u hermes-ollama-relay -n 20)"]


def locate(why: str, check=model_hops, wsl=_is_wsl) -> tuple[str, list[str]]:
    """Which hop a failed question points at: (hop, alert lines); ("", []) when the failure isn't
    about the model or nothing on the path looks broken."""
    if not any(k in why.lower() for k in LLM_DOWN):
        return "", []
    hop, lines = check()
    if hop or not wsl():
        return hop, lines
    return "redirect", ["Ollama and the relay answer from WSL, so the bridge redirect is likely missing: "
                        "sudo systemctl restart hermes-ollama-redirect"]


def ollama_path(why: str, answers=_answers, gateway=_gateway, wsl=_is_wsl) -> list[str]:
    """Which hop to Ollama is broken, as lines for the alert ([] when the failure isn't about the model
    or every hop answers)."""
    return locate(why, lambda: model_hops(answers, gateway, wsl), wsl)[1]


# ---------------------------------------------------------------- fixing a broken hop
# The runner can't restart anything itself (user hermesci, no sudo, NoNewPrivileges). It asks a
# root-owned helper over a Unix socket only group hermesci can open (hermes/ci/hermes-heal.sh, socket
# unit hermes-heal.socket, both from install-pc-runner.sh). The helper takes one word and runs one
# fixed command for it; it never runs code from this checkout.
FIXES = {
    "ollama": "start the 'Hermes Ollama' task on Windows",
    "relay": "restart the relay (hermes-ollama-relay)",
    "redirect": "restart the bridge redirect (hermes-ollama-redirect)",
    "host": "restart Ollama (systemctl restart ollama)",
}
HEAL_SOCKET = "/run/hermes-heal.sock"
NOT_INSTALLED = ("the fixer isn't installed on the PC (once, in WSL from the repo folder: "
                 "sudo bash hermes/ci/install-pc-runner.sh --refresh)")


def heal_request(hop: str, sock: str | None = None, timeout: float = 90) -> tuple[bool, str]:
    """Ask the root helper to fix one hop: (done, what it said)."""
    sock = sock or os.environ.get("HERMES_HEAL_SOCKET", HEAL_SOCKET)
    if not os.path.exists(sock):
        return False, NOT_INSTALLED
    data = b""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(sock)
            s.sendall(f"{hop}\n".encode())
            s.shutdown(socket.SHUT_WR)
            while len(data) < 4000:
                chunk = s.recv(1000)
                if not chunk:
                    break
                data += chunk
    except OSError as e:
        return False, f"couldn't reach the fixer ({type(e).__name__}: {e})"[:200]
    lines = data.decode(errors="replace").strip().splitlines()
    last = lines[-1].strip() if lines else ""
    if last.startswith("ok"):
        return True, last[2:].strip() or "done"
    return False, (last[5:].strip() if last.startswith("error") else last)[:200] or "the fixer gave no answer"


def repair(hop: str, check=model_hops, fix=heal_request, sleep=time.sleep, now=time.time,
           wait: float = 120, step: float = 5) -> tuple[str, list[str]]:
    """Fix `hop`, wait for it to answer, and go on to the next broken hop (starting Ollama can leave
    the relay to restart). Each hop is tried once. Returns (hop still broken or "", what was tried)."""
    tried: list[str] = []
    done: set[str] = set()
    while hop in FIXES and hop not in done:
        done.add(hop)
        say(f"trying to fix it: {FIXES[hop]}")
        ok, out = fix(hop)
        if not ok:
            say(f"the fix didn't run: {out}")
            tried.append(f"tried to {FIXES[hop]}, but it didn't run: {out}")
            return hop, tried
        say(f"fixer: {out}")
        if hop == "redirect":           # invisible from WSL: the question will tell
            tried.append(f"{FIXES[hop]}: done")
            return "", tried
        deadline = now() + wait
        while True:
            left, _ = check()
            if left != hop or now() >= deadline:
                break
            sleep(step)
        tried.append(f"{FIXES[hop]}: " + ("still not answering after "
                                         f"{wait:.0f} s" if left == hop else "done"))
        hop = left
    return hop, tried


def question(qid: str) -> dict:
    for q in json.loads((EVALS / "questions.json").read_text()):
        if q.get("id") == qid:
            return q
    raise SystemExit(f"no question '{qid}' in hermes/evals/questions.json")


def probe(a2a: str, agent: str, qid: str, timeout: float) -> dict:
    """Ask one eval question in a fresh conversation: {"ok", "seconds", "why"}.

    ok means Hermes answered, which is what up/down is about. An answer that fails the
    question's checks (wrong content, a tool where none was wanted) keeps ok and says why:
    a small model's off answer is worth a note, not a "Hermes is down" alert."""
    ev = _load_evals()
    q = question(qid)
    url = f"{a2a.rstrip('/')}/agents/{agent.strip('/')}"
    t0 = time.time()
    box: dict = {}

    def go():
        try:
            box["r"] = ev.ask(url, q["ask"], timeout)
        except Exception as e:  # noqa: BLE001 — any failure is the answer here
            box["e"] = e

    # ask() applies its timeout to each send and wait (and approval rounds can repeat them):
    # one deadline for the whole question keeps the run inside the job's time limit
    t = threading.Thread(target=go, daemon=True)
    t.start()
    t.join(timeout + 30)
    secs = round(time.time() - t0, 1)
    if t.is_alive():
        return {"id": qid, "ok": False, "seconds": secs, "why": f"no answer within {timeout + 30:.0f} s"}
    if "e" in box:
        return {"id": qid, "ok": False, "seconds": secs, "why": str(box["e"])[:200]}
    text, tools, secs, used = box["r"]
    secs = round(secs, 1)
    if used.get("state", "completed") != "completed":
        return {"id": qid, "ok": False, "seconds": secs,
                "why": f"the A2A task ended {used.get('state') or '?'}" + (f": {text[:150]}" if text else "")}
    if not text:
        return {"id": qid, "ok": False, "seconds": secs, "why": "empty answer"}
    return {"id": qid, "ok": True, "seconds": secs, "why": "; ".join(ev.score(q, text, tools))[:200]}


# ---------------------------------------------------------------- state and Telegram
def load_state(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state))
    os.replace(tmp, path)


def telegram(text: str) -> bool:
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN", ""), os.environ.get("TELEGRAM_CHAT_ID", "")
    if not (token and chat):
        print("::warning::TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not set: message not sent")
        return False
    data = urllib.parse.urlencode({"chat_id": chat, "text": text, "disable_web_page_preview": "true"}).encode()
    try:
        urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data=data, timeout=20).close()
        return True
    except OSError as e:
        print(f"::warning::Telegram message failed: {type(e).__name__}")
        return False


def say(text: str) -> None:
    """A progress line, printed at once so it shows live on the GitHub run page."""
    print(f"{time.strftime('%H:%M:%S')} {text}", flush=True)


def _argo_line(st: dict | None) -> str:
    argo = (st or {}).get("argocd") or {}
    if st is None:
        return "hermes-status isn't answering"
    if argo.get("error"):
        return f"Argo CD unreadable ({str(argo['error'])[:80]})"
    return (f"Argo CD on {str(argo.get('revision') or '?')[:7]}, "
            f"{argo.get('sync', '?')} · {argo.get('health', '?')}")


def summary(lines: list[str]) -> None:
    for line in lines:
        print(line)
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")


def _ago(seconds: float) -> str:
    m = int(seconds // 60)
    return f"{m} min" if m < 120 else f"{m // 60} h {m % 60} min"


OUTBOX_MAX, OUTBOX_HOURS = 10, 24


def deliver(state: dict, send, now: float, msg: str | None = None) -> bool:
    """Send msg after any messages that failed to send before, in order. What Telegram doesn't
    take stays in state["outbox"] and goes out on the next run (dropped after a day)."""
    box = [m for m in state.get("outbox", []) if now - m[0] < OUTBOX_HOURS * 3600]
    if msg:
        box.append([now, msg])
    left = []
    for ts, text in box:
        late = f"\n(sent late: from {_ago(now - ts)} ago)" if now - ts >= 300 else ""
        if left or not send(text + late):
            left.append([ts, text])
    if left:
        state["outbox"] = left[-OUTBOX_MAX:]
    else:
        state.pop("outbox", None)
    return not left


# ---------------------------------------------------------------- the run
def decide(state: dict, why: list[str], now: float, remind_h: float) -> str | None:
    """The message for a check's outcome (None = say nothing). Updates state."""
    if why:
        if not state.get("down"):
            state.update(down=True, since=now, told_at=now)
            return "🩺 Hermes is down (the PC is on):\n" + "\n".join(f"• {w}" for w in why)
        if remind_h and now - state.get("told_at", 0) >= remind_h * 3600:
            state["told_at"] = now
            return (f"🩺 Hermes is still down ({_ago(now - state.get('since', now))}):\n"
                    + "\n".join(f"• {w}" for w in why))
        return None
    if state.pop("down", False):
        since = state.pop("since", now)
        state.pop("told_at", None)
        return f"✅ Hermes is healthy again (was down about {_ago(now - since)})."
    return None


def record(state: dict, r: dict, why: str, rev: str, ts: float) -> None:
    state["probe_at"] = int(ts)
    hist = state.setdefault("probes", [])
    hist.append({"ts": state["probe_at"], "why": why, "rev": rev[:7], "ok": r["ok"],
                 "seconds": r["seconds"], "note": r["why"][:120]})
    del hist[:-KEEP]


def _ago_s(seconds: float) -> str:
    m, s = divmod(int(seconds), 60)
    return f"{m}m {s:02d}s"


def _told(sent: bool) -> str:
    return "sent to Telegram" if sent else "Telegram didn't take it; the next run tries again"


def asked(a, ask) -> dict:
    say(f"asking Hermes the test question '{a.ask}' (limit {a.timeout:.0f} s)")
    r = ask(a.a2a_url, a.agent, a.ask, a.timeout)
    say(f"answered in {r['seconds']:.0f} s" + (f" (note: {r['why']})" if r["why"] else "")
        if r["ok"] else f"no answer after {r['seconds']:.0f} s: {r['why']}")
    return r


def note_fix(state: dict, tried: list[str], ts: float) -> None:
    if tried:
        hist = state.setdefault("fixes", [])
        hist.append({"ts": int(ts), "tried": tried})
        del hist[:-KEEP]


def _tried(tried: list[str]) -> list[str]:
    return [f"tried: {t}" for t in tried]


def ask_and_heal(a, ask, locate, check, fix, sleep, now, state) -> tuple[dict, list[str], list[str]]:
    """Ask the test question; when it fails on the model link, fix the broken hop and ask once more.
    Returns (the last answer, lines on the broken hop, what was tried)."""
    r = asked(a, ask)
    if r["ok"]:
        return r, [], []
    hop, hops = locate(r["why"])
    for h in hops:
        say(h)
    if hop not in FIXES:
        return r, hops, []
    left, tried = repair(hop, check, fix, sleep, now)
    note_fix(state, tried, now())
    if left:
        return r, check()[1] or hops, tried
    r2 = asked(a, ask)
    if r2["ok"]:
        say("fixed: Hermes answers again, no alert needed")
        return r2, [], tried
    return r2, locate(r2["why"])[1], tried


def run(a, sleep=time.sleep, now=time.time, get_status=status, ask=probe, send=telegram,
        compare=github_compare, locate=locate, check=model_hops, fix=heal_request) -> int:
    state_path = Path(a.state).expanduser()
    state = load_state(state_path)
    agent = a.agent.split("/")[-1]
    lines: list[str] = []

    t0 = now()
    if a.deploy:
        say(f"after deploy: waiting up to {a.deploy_wait // 60} min for Argo CD to sync {a.deploy[:7]} "
            f"(or a later commit) and for Hermes to be Ready")
        deadline = t0 + a.deploy_wait
        st = get_status(a.status_url)
        while True:
            synced, why = synced_to(st, a.deploy, compare), problems(st, agent)
            if synced and not why:
                say(f"{_argo_line(st)}: synced, Hermes Ready")
                break
            say(f"{_ago_s(now() - t0)} of {a.deploy_wait // 60} min: {_argo_line(st)}"
                + ("" if synced else f", not yet {a.deploy[:7]}")
                + (f"; {'; '.join(why)}" if why else ""))
            if now() >= deadline:
                break
            sleep(a.poll)
            st = get_status(a.status_url)
        why = problems(st, agent)
        if not synced_to(st, a.deploy, compare) and not why:
            argo = (st or {}).get("argocd") or {}
            why = [f"Argo CD didn't sync {a.deploy[:7]} in {a.deploy_wait // 60} min "
                   f"(it's on {argo.get('revision') or '?'}, {argo.get('sync', '?')} · {argo.get('health', '?')})"]
        if why:
            msg = f"🩺 Hermes after deploy {a.deploy[:7]}: not up.\n" + "\n".join(f"• {w}" for w in why)
            state.update(down=True, since=state.get("since", now()), told_at=now())
            sent = deliver(state, send, now(), msg)
            save_state(state_path, state)
            say(f"not up: {_told(sent)}")
            summary([msg])
            return 1
        r, hops, tried = ask_and_heal(a, ask, locate, check, fix, sleep, now, state)
        record(state, r, "deploy", a.deploy, now())
        back = decide(state, [] if r["ok"] else [f"didn't answer the test question: {r['why']}", *hops,
                                                 *_tried(tried)],
                      now(), a.remind_hours)
        if r["ok"]:
            note = f" (but: {r['why']})" if r["why"] else ""
            fixed = f" after a fix ({'; '.join(tried)})" if tried else ""
            msg = (f"🚀 Hermes after deploy {a.deploy[:7]}: answered the test question in {r['seconds']:.0f} s"
                   f"{fixed}{note}.")
        else:
            msg = f"🩺 Hermes after deploy {a.deploy[:7]}: didn't answer the test question ({r['why']})."
            msg += "".join(f"\n• {h}" for h in [*hops, *_tried(tried)])
        if back and back.startswith("✅"):
            msg += "\n" + back
        sent = deliver(state, send, now(), msg)
        save_state(state_path, state)
        say(_told(sent))
        summary([msg])
        return 0 if r["ok"] else 1

    why: list[str] = []
    for i in range(max(1, a.tries)):
        st = get_status(a.status_url)
        why = problems(st, agent)
        say(f"look {i + 1} of {a.tries}: {_argo_line(st)}; " + ("; ".join(why) if why else "Hermes Ready"))
        if not why:
            break
        lines.append(f"look {i + 1}: " + "; ".join(why))
        if i + 1 < a.tries:
            sleep(a.gap)
    r = None
    tried: list[str] = []
    if not why:
        # the model link, every hour (cheap): fix a broken hop before anyone has to ask Hermes
        hop, hops = check()
        if hop:
            for h in hops:
                say(h)
            left, tried = repair(hop, check, fix, sleep, now)
            note_fix(state, tried, now())
            if left:
                why = [*(check()[1] or hops), *_tried(tried)]
                lines.append("model link: " + "; ".join(why))
            elif tried:
                say("fixed: the model link answers again, no alert needed")
    # while down (also after a failed question), ask again every run: a healthy cluster alone isn't
    # proof that Hermes answers again
    due = state.get("down") or (a.probe_hours > 0 and now() - state.get("probe_at", 0) >= a.probe_hours * 3600)
    if not why and due:
        r, hops, t2 = ask_and_heal(a, ask, locate, check, fix, sleep, now, state)
        tried += t2
        record(state, r, "schedule", "", now())
        if not r["ok"]:
            why = [f"didn't answer the test question: {r['why']}", *hops, *_tried(t2)]
    msg = decide(state, why, now(), a.remind_hours)
    if msg:
        lines.append(msg)
    if r and r["ok"] and r["seconds"] > a.slow:
        slow = f"🐢 Hermes is slow: {r['seconds']:.0f} s for the daily test question (limit {a.slow} s)."
        msg = f"{msg}\n{slow}" if msg else slow
        lines.append(slow)
    if r and r["ok"] and r["why"]:
        off = f"⚠️ Hermes answered the test question, but the answer failed its check: {r['why']}"
        msg = f"{msg}\n{off}" if msg else off
        lines.append(off)
    sent = deliver(state, send, now(), msg)
    if not sent:
        lines.append(f"Telegram didn't take {len(state['outbox'])} message(s); the next run tries again")
    save_state(state_path, state)
    if r and r["ok"]:
        lines.append(f"test question '{a.ask}': {r['seconds']:.0f} s" + (f" ({r['why']})" if r["why"] else ""))
    if tried and not why:
        lines.append("fixed without an alert: " + "; ".join(tried))
    lines.append("Hermes is down" if why else "Hermes is healthy")
    say(("Hermes is down" if why else "Hermes is healthy") + (f": {_told(sent)}" if msg else ""))
    summary(lines)
    return 1 if why else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--deploy", metavar="SHA", default="", help="after a merge: wait for Argo CD to sync this commit")
    ap.add_argument("--status-url", default=os.environ.get("HERMES_STATUS_URL", "http://127.0.0.1:18084"))
    ap.add_argument("--a2a-url", default=os.environ.get("HERMES_A2A_URL", "http://127.0.0.1:18083"))
    ap.add_argument("--agent", default="kagent/hermes")
    ap.add_argument("--ask", default="who-are-you", help="eval question id (hermes/evals/questions.json)")
    ap.add_argument("--timeout", type=float, default=300, help="seconds for the test question")
    ap.add_argument("--slow", type=float, default=120, help="daily answer slower than this sends 🐢")
    ap.add_argument("--probe-hours", type=float, default=24, help="scheduled test question every N h (0 = never)")
    ap.add_argument("--tries", type=int, default=4, help="looks before a scheduled check calls it down")
    ap.add_argument("--gap", type=float, default=180, help="seconds between those looks")
    ap.add_argument("--deploy-wait", type=int, default=900, help="seconds to wait for Argo CD after a merge")
    ap.add_argument("--poll", type=float, default=20)
    ap.add_argument("--remind-hours", type=float, default=12, help="repeat the down alert (0 = never)")
    ap.add_argument("--state", default=os.environ.get("HERMES_HEALTH_STATE", "~/.cache/hermes-health/state.json"))
    return run(ap.parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
