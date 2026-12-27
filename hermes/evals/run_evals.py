#!/usr/bin/env python3
"""Ask Hermes a fixed set of questions and score the answers, so "smarter" is measured, not guessed.

    python3 hermes/evals/run_evals.py --url http://192.168.1.2:8083           # all questions
    python3 hermes/evals/run_evals.py --url http://192.168.1.2:8083 --only pi-ok,raid

Every question runs in a fresh conversation. Checks per question (questions.json):
  tools_all   every one of these tools must be called
  tools_any   at least one of these must be called
  tools_none  no tools at all (chat questions)
  tools_never none of these tools (e.g. no restart_container for a CPU question)
  include_any the answer names at least one of these
  max_words   the answer is at most this long
  german      the answer is in German
And on every answer: no filler ("Great question", "As an AI"), no leaked <think> text, no tool call
printed as JSON, no "Nous Research".
Speed is recorded too, so a change can be shown to help: seconds per question, the tool calls made, and
from kagent's kagent.dev/a2a/usage metadata the largest model call's tokens read (prompt) and written.
The prompt tokens of a question that needs no tools ("who are you?") are Hermes's fixed load: his
instructions plus every bound tool's description, read again on every turn.
Quick asks (status checks like "is jellyfin up?") are sent the way the Telegram bot sends them, with qwen3's
"/no_think" switch (scripts/gsbot/hermes_quick.py; the rest get "/think"), and the summary gives their median time apart from
the rest. qwen3 reads that switch itself; qwen3.5 (Hermes since 2026-12-19) has none, and Hermes's
think-switch proxy (hermes/think-switch) turns it into Ollama's "think": false. --no-think off sends every ask with thinking on, so one run against the same Hermes is the
"before" and a default run the "after":
    python3 hermes/evals/run_evals.py --url http://192.168.1.2:8083 --no-think off
    python3 hermes/evals/run_evals.py --url http://192.168.1.2:8083
Approval requests (restart_container, ssh_confirm...) count as a call and are always DENIED here, so a run
never changes the Pi. Results are saved next to this file as results-<time>.json (git-ignored).
Only the standard library is used, so it runs on the Pi or the PC.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.request
import uuid
from pathlib import Path

HITL = "https://kagent.dev/extensions/hitl/v1"
DONE = {"completed", "failed", "canceled", "rejected"}
BAD = ["as an ai", "nous research", "great question", "i'd be happy", "i would be happy",
       "<think>", "</think>", "<tool_call>", '"arguments"']
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "scripts" / "gsbot"))
import hermes_quick  # noqa: E402  (standard library only, shared with the bot)


def rpc(url: str, method: str, params: dict, timeout: float) -> dict:
    body = {"jsonrpc": "2.0", "id": uuid.uuid4().hex, "method": method, "params": params}
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={
        "Content-Type": "application/json", "A2A-Version": "1.0", "A2A-Extensions": HITL})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        out = json.loads(r.read().decode() or "{}")
    if out.get("error"):
        raise RuntimeError(str(out["error"])[:300])
    res = out.get("result") or {}
    return res.get("task") or res


def state(task: dict) -> str:
    return str((task.get("status") or {}).get("state", "")).lower().replace("task_state_", "").replace("_", "-")


def message(text: str | None, ctx: str | None = None, task_id: str | None = None, hitl: dict | None = None) -> dict:
    m = {"messageId": uuid.uuid4().hex, "role": "ROLE_USER", "extensions": [HITL],
         "parts": [{"text": text or "Denied"}]}
    if ctx:
        m["contextId"] = ctx
    if task_id:
        m["taskId"] = task_id
    if hitl:
        m["metadata"] = {HITL: hitl}
    return m


def wait(url: str, task: dict, timeout: float) -> dict:
    t0 = time.time()
    while state(task) not in DONE | {"input-required", "auth-required"}:
        if time.time() - t0 > timeout:
            raise TimeoutError(f"no answer after {timeout:.0f}s")
        time.sleep(3)
        task = rpc(url, "GetTask", {"id": task.get("id")}, 30)
    return task


def tool_names(task: dict) -> list[str]:
    names = []
    for m in list(task.get("artifacts") or []) + list(task.get("history") or []):
        for p in m.get("parts") or []:
            d = p.get("data") if isinstance(p, dict) else None
            if isinstance(d, dict):
                n = d.get("name") or (d.get("function_call") or {}).get("name")
                if n and ("args" in d or "function_call" in d or "response" in d) and n not in names:
                    names.append(n)
    return names


def tool_calls(task: dict) -> int:
    """How many tool calls the model made (each call counts, also a repeat of the same tool)."""
    n = 0
    for m in list(task.get("artifacts") or []) + list(task.get("history") or []):
        for p in m.get("parts") or []:
            d = p.get("data") if isinstance(p, dict) else None
            if not isinstance(d, dict):
                continue
            name = d.get("name") or (d.get("function_call") or {}).get("name")
            if name and ("args" in d or "function_call" in d):
                n += 1
    return n


USAGE = "kagent.dev/a2a/usage"


def usage(task: dict) -> dict:
    """The largest model call of this turn, from kagent's usage metadata: tokens read and written.
    Empty when kagent didn't send any."""
    best: dict = {}
    holders = (list(task.get("artifacts") or []) + list(task.get("history") or [])
               + [((task.get("status") or {}).get("message") or {})])
    for h in holders:
        u = ((h or {}).get("metadata") or {}).get(USAGE)
        if not isinstance(u, dict):
            continue
        try:
            row = {"prompt": int(u.get("promptTokenCount") or 0),
                   "output": int(u.get("candidatesTokenCount") or 0),
                   "total": int(u.get("totalTokenCount") or 0)}
        except (TypeError, ValueError):
            continue
        if row["total"] > best.get("total", -1):
            best = row
    return best


def answer(task: dict) -> str:
    text = ""
    for a in task.get("artifacts") or []:
        for p in a.get("parts") or []:
            if isinstance(p, dict) and p.get("text") and p["text"].strip():
                text = p["text"].strip()
    if not text:
        parts = ((task.get("status") or {}).get("message") or {}).get("parts") or []
        text = "\n".join(p["text"] for p in parts if isinstance(p, dict) and p.get("text")).strip()
    return text


def ask(url: str, q: str, timeout: float, quick: bool | None = None) -> tuple[str, list[str], float, dict]:
    """quick: the switch the bot would add (True "/no_think", False "/think"); None sends the ask as it is."""
    t0 = time.time()
    sent = q if quick is None else hermes_quick.mark(q, quick)
    task = wait(url, rpc(url, "SendMessage", {"message": message(sent)}, timeout), timeout)
    tools: list[str] = []
    calls, used = 0, {}
    for _ in range(4):                       # deny every approval request, then let it finish
        tools += [n for n in tool_names(task) if n not in tools]
        calls, used = _more(calls, used, task)
        req = ((((task.get("status") or {}).get("message") or {}).get("metadata") or {}).get(HITL))
        if state(task) != "input-required" or not isinstance(req, dict):
            break
        asked = req.get("tools") or []
        tools += [t.get("name") for t in asked if t.get("name") not in tools]
        hitl = {"type": "tool_approval_response", "approvals": [
            {"id": t.get("id"), "approved": False,
             "rejection_reason": "Test run: denied automatically. Stop and report what you found."}
            for t in asked]}
        task = wait(url, rpc(url, "SendMessage", {"message": message(
            None, task.get("contextId"), task.get("id"), hitl)}, timeout), timeout)
    tools += [n for n in tool_names(task) if n not in tools]
    calls, used = _more(calls, used, task)
    return answer(task), tools, time.time() - t0, {**used, "tool_calls": calls, "state": state(task)}


def _more(calls: int, used: dict, task: dict) -> tuple[int, dict]:
    """Keep the higher tool-call count and the larger usage across the denied-approval rounds."""
    u = usage(task)
    return max(calls, tool_calls(task)), (u if u.get("total", 0) > used.get("total", 0) else used)


def score(case: dict, text: str, tools: list[str]) -> list[str]:
    fails = []
    low = text.lower()
    if not text:
        fails.append("empty answer")
    for t in case.get("tools_all", []):
        if t not in tools:
            fails.append(f"didn't call {t}")
    if case.get("tools_any") and not set(case["tools_any"]) & set(tools):
        fails.append(f"called none of {', '.join(case['tools_any'])}")
    for t in case.get("tools_never", []):
        if t in tools:
            fails.append(f"called {t}, which this question must not lead to")
    if case.get("tools_none") and tools:
        fails.append(f"used tools for a chat question ({', '.join(tools)})")
    if case.get("include_any") and not any(w.lower() in low for w in case["include_any"]):
        fails.append(f"doesn't mention {' / '.join(case['include_any'])}")
    if case.get("max_words") and len(text.split()) > case["max_words"]:
        fails.append(f"too long ({len(text.split())} words > {case['max_words']})")
    if case.get("german") and not re.search(r"[äöüß]|\b(der|die|das|ist|und)\b", text):
        fails.append("didn't answer in German")
    fails += [f"contains {b!r}" for b in BAD if b in low]
    return fails


def median(xs: list) -> float:
    xs = sorted(xs)
    return xs[len(xs) // 2] if xs else 0


def summary(results: list[dict], cases: list[dict], passed: int) -> str:
    """One line to compare runs: passes, median seconds, median tokens read, and the fixed load."""
    secs = [r["seconds"] for r in results if r["seconds"]]
    prompts = [r["prompt_tokens"] for r in results if r.get("prompt_tokens")]
    no_tools = {c["id"] for c in cases if c.get("tools_none")}
    fixed = [r["prompt_tokens"] for r in results
             if r["id"] in no_tools and r.get("prompt_tokens") and not r.get("tool_calls")]
    out = f"{passed}/{len(cases)} passed"
    if secs:
        out += f", median {median(secs):.0f}s per question"
    if prompts:
        out += f", median {median(prompts):.0f} tokens read per model call"
    if fixed:
        out += f", fixed load {min(fixed)} tokens"
    for label, want in (("quick asks", True), ("the rest", False)) if any(r.get("quick_ask") for r in results) else ():
        rows = [r for r in results if bool(r.get("quick_ask")) == want and r["seconds"]]
        if rows:
            outs = [r["output_tokens"] for r in rows if r.get("output_tokens")]
            out += (f"\n{label} ({len(rows)}{', no thinking' if want and rows[0].get('no_think') else ''}): "
                    f"median {median([r['seconds'] for r in rows]):.0f}s")
            if outs:
                out += f", {median(outs):.0f} tokens written"
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", required=True, help="kagent A2A address, e.g. http://192.168.1.2:8083")
    ap.add_argument("--agent", default="kagent/hermes")
    ap.add_argument("--only", default="", help="comma-separated question ids")
    ap.add_argument("--timeout", type=float, default=300)
    ap.add_argument("--no-think", choices=["on", "off"], default="on",
                    help="on (default): quick asks skip qwen3's thinking, as in the bot; off: every ask thinks")
    a = ap.parse_args()
    url = f"{a.url.rstrip('/')}/agents/{a.agent.strip('/')}"
    cases = json.loads((HERE / "questions.json").read_text())
    if a.only:
        keep = {item.strip() for item in a.only.split(",") if item.strip()}
        known = {c["id"] for c in cases}
        unknown = keep - known
        if unknown:
            ap.error("unknown question id(s): " + ", ".join(sorted(unknown)))
        if not keep:
            ap.error("--only must name at least one question id")
        cases = [c for c in cases if c["id"] in keep]
    results, passed = [], 0
    for c in cases:
        quick = hermes_quick.is_quick(c["ask"])
        try:
            text, tools, secs, used = ask(url, c["ask"], a.timeout, quick if a.no_think == "on" else None)
            fails = score(c, text, tools)
        except Exception as e:  # noqa: BLE001 — one broken question must not stop the run
            text, tools, secs, used, fails = "", [], 0.0, {}, [f"error: {e}"]
        ok = not fails
        passed += ok
        tok = f"{used['prompt']:>6} in {used['output']:>5} out" if used.get("total") else f"{'-':>19}"
        print(f"{'PASS' if ok else 'FAIL'}  {c['id']:<17} {'⚡' if quick else ' '} {secs:5.0f}s  {tok}  "
              f"{used.get('tool_calls', 0)} calls  tools: {', '.join(tools) or '-'}")
        for f in fails:
            print(f"      - {f}")
        results.append({"id": c["id"], "ask": c["ask"], "pass": ok, "fails": fails, "tools": tools,
                        "seconds": round(secs, 1), "prompt_tokens": used.get("prompt"),
                        "output_tokens": used.get("output"), "tool_calls": used.get("tool_calls"),
                        "quick_ask": quick, "no_think": quick and a.no_think == "on",
                        "answer": text})
    print("\n" + summary(results, cases, passed))
    out = HERE / f"results-{time.strftime('%Y%m%d-%H%M%S')}.json"
    out.write_text(json.dumps(results, ensure_ascii=False, indent=1))
    print(f"answers saved to {out}")
    return 0 if passed == len(cases) else 1


if __name__ == "__main__":
    sys.exit(main())
