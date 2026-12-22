"""
🏃 ghrunners.py — your self-hosted GitHub Actions runners  (/ghr)
=================================================================
/ghr lists every self-hosted runner of the repo: online or offline, busy or idle,
and the result of the last job it ran. Tap a runner to see that job: workflow,
branch or PR, when, how long, which step failed, and the end of that step's log.
From there: 📄 the failed step's whole log as a file, 🌐 the job on GitHub, and the
runner's earlier jobs.

How it finds a runner's jobs: GitHub has no "jobs of runner X" call, so the bot reads
the newest workflow runs and their jobs (GHR_SCAN_RUNS, default 25) and matches
each job's runner name. A runner with nothing in that window is searched further
back when you tap it (up to GHR_DEEP_RUNS, default 100).

Token (scripts/gsbot/.env): GHR_GITHUB_TOKEN, or GITHUB_TOKEN when that isn't set.
A fine-grained token for this repo needs
    Administration: Read-only   (the runner list and online/offline)
    Actions: Read-only          (runs, jobs, logs)
A classic token needs the repo scope. The bot only reads: it never changes a runner
or re-runs a job.

Logs: GitHub already hides the repo's secrets as ***; on top of that, every key /
token / password value from the bot's own settings and anything that looks like a
GitHub or Telegram token is replaced before a line is shown or sent.

Settings (.env, all optional)
  GHR_GITHUB_TOKEN   token for /ghr (default: GITHUB_TOKEN)
  GSBOT_GITHUB_REPO  owner/repo (default your-github-user/homelab-as-code)
  GHR_SCAN_RUNS      newest runs read for the list (default 25)
  GHR_DEEP_RUNS      how far back a tapped runner is searched (default 100)

Callback prefix "gr:"
"""
from __future__ import annotations

import asyncio
import html
import io
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputFile, Update
from telegram.error import TelegramError
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name, default) or "").strip()


def _int_env(name: str, default: int) -> int:
    try:
        return max(1, int(_env(name, str(default))))
    except ValueError:
        return default


OWNER_ID = int(_env("TELEGRAM_ALLOWED_USER_ID", "0") or "0")
REPO = _env("GSBOT_GITHUB_REPO", "your-github-user/homelab-as-code")
TOKEN = _env("GHR_GITHUB_TOKEN") or _env("GITHUB_TOKEN")
SCAN_RUNS = _int_env("GHR_SCAN_RUNS", 25)
DEEP_RUNS = _int_env("GHR_DEEP_RUNS", 100)
API = "https://api.github.com"
CACHE_SECONDS = 45
TAIL_LINES = 25
LOG_MAX_BYTES = 8 * 1024 * 1024        # a job log bigger than this is cut (the end is kept)
FILE_MAX_BYTES = 1024 * 1024           # the 📄 file keeps the last 1 MB of the step
EARLIER_MAX = 5
SETUP_HELP = ("The token needs, for this repo: <b>Administration: Read-only</b> (runners) and "
              "<b>Actions: Read-only</b> (runs, jobs, logs).\n"
              "github.com → Settings → Developer settings → Fine-grained tokens → edit the bot's token "
              "(or make one), then put it in <code>scripts/gsbot/.env</code> as <code>GHR_GITHUB_TOKEN=</code> "
              "(or <code>GITHUB_TOKEN=</code>) and /fix → Restart.")

# runs that never got a runner: no point reading their jobs
_NO_RUNNER = {"skipped", "action_required"}
_WAITING = {"queued", "waiting", "pending", "requested"}
ICONS = {"success": "✅", "failure": "❌", "cancelled": "⏹", "timed_out": "⏱", "skipped": "⏭",
         "neutral": "➖", "action_required": "✋", "startup_failure": "❌", "stale": "➖"}


class GhError(Exception):
    """kind: token (none set), perm (401/403), gone (404/410), net (anything else)."""

    def __init__(self, kind: str, msg: str = ""):
        super().__init__(msg or kind)
        self.kind = kind


# =============================================================
# 🔐 keeping secrets out of what we show
# =============================================================
_SECRET_NAME = re.compile(r"(API_KEY|TOKEN|PASS|PASSWORD|SECRET|PRIVATE_KEY|AUTH|APIKEY)$")
_PATTERNS = [
    (re.compile(r"\b(gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})"), "***"),
    (re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{30,}\b"), "***"),                      # Telegram bot token
    (re.compile(r"(?i)\b(bearer|token|basic)\s+[A-Za-z0-9._~+/=-]{16,}"), r"\1 ***"),
    (re.compile(r"(?i)\b([A-Z0-9_]*(?:api[_-]?key|apikey|token|password|passwd|secret))(\s*[=:]\s*)"
                r"(?!\*\*\*)[^\s'\"&,;]{4,}"), r"\1\2***"),
    (re.compile(r"(https?://)[^/\s:@]+:[^/\s@]+@"), r"\1***@"),                    # user:pass@host
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"), "*** private key ***"),
]


def _secret_values() -> list[str]:
    vals = set()
    for k, v in os.environ.items():
        v = (v or "").strip()
        if len(v) >= 6 and _SECRET_NAME.search(k.upper()):
            vals.add(v)
            q = urllib.parse.quote(v, safe="")
            if q != v:
                vals.add(q)
    return sorted(vals, key=len, reverse=True)


def redact(text: str) -> str:
    s = str(text or "")
    for v in _secret_values():
        s = s.replace(v, "***")
    for rx, rep in _PATTERNS:
        s = rx.sub(rep, s)
    return s


# =============================================================
# 🌐 GitHub
# =============================================================
def _headers(auth: bool = True) -> dict:
    h = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
         "User-Agent": "gsbot-ghr"}
    if auth:
        h["Authorization"] = f"Bearer {TOKEN}"
    return h


def _http_error(e: urllib.error.HTTPError) -> GhError:
    try:
        msg = json.loads(e.read().decode("utf-8", "replace")).get("message", "")
    except Exception:  # noqa: BLE001
        msg = ""
    if e.code in (401, 403):
        return GhError("perm", f"HTTP {e.code} {msg}".strip())
    if e.code in (404, 410):
        return GhError("gone", f"HTTP {e.code} {msg}".strip())
    return GhError("net", f"HTTP {e.code} {msg}".strip())


def api(path: str, params: dict | None = None) -> dict:
    if not TOKEN:
        raise GhError("token")
    url = f"{API}/repos/{REPO}/{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers=_headers())
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        raise _http_error(e) from None
    except Exception as e:  # noqa: BLE001
        raise GhError("net", redact(str(e))[:200]) from None


class _KeepRedirect(urllib.request.HTTPRedirectHandler):
    """Don't follow: the log lives on a storage host that must not get our token."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None

    def http_error_302(self, req, fp, code, msg, headers):
        return fp

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def job_log(job_id: int) -> str:
    """The job's whole log as text (GitHub answers with a short-lived link to it)."""
    if not TOKEN:
        raise GhError("token")
    req = urllib.request.Request(f"{API}/repos/{REPO}/actions/jobs/{int(job_id)}/logs", headers=_headers())
    opener = urllib.request.build_opener(_KeepRedirect)
    try:
        r = opener.open(req, timeout=20)
        try:
            code = getattr(r, "status", None) or r.getcode()
            if code in (301, 302, 303, 307, 308):
                where = r.headers.get("Location", "")
                if not where.startswith(API.split("://")[0] + "://"):   # https in real use
                    raise GhError("net", "GitHub sent no log link")
                r2 = urllib.request.urlopen(urllib.request.Request(where, headers={"User-Agent": "gsbot-ghr"}),
                                            timeout=30)
                with r2:
                    data = r2.read(LOG_MAX_BYTES + 1)
            else:
                data = r.read(LOG_MAX_BYTES + 1)
        finally:
            r.close()
    except GhError:
        raise
    except urllib.error.HTTPError as e:
        raise _http_error(e) from None
    except Exception as e:  # noqa: BLE001
        raise GhError("net", redact(str(e))[:200]) from None
    return data[-LOG_MAX_BYTES:].decode("utf-8", "replace")


def list_runners() -> list[dict]:
    out = []
    page = 1
    while page <= 5:
        d = api("actions/runners", {"per_page": 100, "page": page})
        out += d.get("runners") or []
        if len(out) >= int(d.get("total_count") or 0) or not d.get("runners"):
            break
        page += 1
    return sorted(out, key=lambda r: (r.get("status") != "online", (r.get("name") or "").lower()))


def _useful_runs(page: int) -> tuple[list[dict], bool]:
    """Runs on one page that can have a runner's job: (runs, more pages exist)."""
    d = api("actions/runs", {"per_page": 100, "page": page})
    runs = d.get("workflow_runs") or []
    keep = [r for r in runs if r.get("conclusion") not in _NO_RUNNER and r.get("status") not in _WAITING]
    return keep, len(runs) == 100


def _run_info(run: dict) -> dict:
    prs = run.get("pull_requests") or []
    return {"run_title": run.get("display_title") or "", "event": run.get("event") or "",
            "pr": prs[0].get("number") if prs else None}


def _jobs_of(run: dict) -> list[dict]:
    d = api(f"actions/runs/{int(run['id'])}/jobs", {"per_page": 100, "filter": "latest"})
    info = _run_info(run)
    jobs = []
    for j in d.get("jobs") or []:
        if j.get("runner_name"):
            j.update(info)
            jobs.append(j)
    return jobs


def _read_jobs(runs: list[dict]) -> list[dict]:
    if not runs:
        return []
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_safe_jobs_of, runs))
    return [j for lst in results for j in lst]


def _safe_jobs_of(run: dict) -> list[dict]:
    try:
        return _jobs_of(run)
    except GhError as e:
        if e.kind == "perm":
            raise
        return []


def _when(j: dict) -> str:
    return j.get("started_at") or j.get("created_at") or ""


def _by_runner(jobs: list[dict]) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for j in sorted(jobs, key=_when, reverse=True):
        out.setdefault(j["runner_name"], []).append(j)
    return out


_CACHE: dict = {}
_CACHE_LOCK = threading.Lock()


def scan(force: bool = False) -> dict:
    """{"runners": [...], "jobs": {runner name: [jobs, newest first]}, "runs": n, "t": time}"""
    with _CACHE_LOCK:
        if not force and _CACHE and time.time() - _CACHE["t"] < CACHE_SECONDS:
            return _CACHE
    runners = list_runners()
    runs, page = [], 1
    while len(runs) < SCAN_RUNS and page <= 5:
        keep, more = _useful_runs(page)
        runs += keep
        if not more:
            break
        page += 1
    runs = runs[:SCAN_RUNS]
    data = {"runners": runners, "jobs": _by_runner(_read_jobs(runs)), "runs": len(runs), "t": time.time()}
    with _CACHE_LOCK:
        _CACHE.clear()
        _CACHE.update(data)
    return data


_DEEP: dict[str, tuple[float, list[dict]]] = {}


def jobs_for(name: str, data: dict) -> list[dict]:
    """This runner's jobs: from the scan, or searched further back when it had none there."""
    found = data["jobs"].get(name) or []
    if found:
        return found
    hit = _DEEP.get(name)
    if hit and hit[0] >= data["t"]:
        return hit[1]
    found = _deep_search(name, data)
    _DEEP[name] = (time.time(), found)
    return found


def _deep_search(name: str, data: dict) -> list[dict]:
    seen = data["runs"]
    runs, page = [], 1
    while len(runs) < DEEP_RUNS and page <= 10:
        keep, more = _useful_runs(page)
        runs += keep
        if not more:
            break
        page += 1
    older = runs[seen:DEEP_RUNS]
    for i in range(0, len(older), 20):          # stop as soon as a batch has one
        hits = [j for j in _read_jobs(older[i:i + 20]) if j["runner_name"] == name]
        if hits:
            return sorted(hits, key=_when, reverse=True)
    return []


def get_job(job_id: int) -> dict:
    j = api(f"actions/jobs/{int(job_id)}")
    try:
        j.update(_run_info(api(f"actions/runs/{int(j['run_id'])}")))
    except (GhError, KeyError, TypeError, ValueError):
        pass
    return j


# =============================================================
# 📜 log → the failed step
# =============================================================
_TS = re.compile(r"^﻿?\d{4}-\d\d-\d\dT[\d:.]+Z ?")
_HIGHLIGHT = re.compile(r"^(FAIL|ERROR): |^FAILED \(|^E\s{2,}\S|\b(error|fatal)(\[|:)", re.IGNORECASE)


def failed_section(log: str, step_name: str = "") -> tuple[str, list[str]]:
    """(step title, its lines up to and incl. the error lines). Timestamps removed.

    Steps are the log's "##[group]Run …" blocks; the failed one is the block that holds
    the first ##[error]. No error line (runner lost, cancelled): the last lines of the log."""
    lines = [_TS.sub("", ln.rstrip("\r")) for ln in log.split("\n")]
    err_idx = next((i for i, ln in enumerate(lines) if ln.startswith("##[error]")), None)
    if err_idx is None:
        return step_name or "end of the log", lines[-200:]
    start, title = 0, step_name
    for i in range(err_idx, -1, -1):
        if lines[i].startswith("##[group]Run "):
            start, title = i, step_name or lines[i][len("##[group]Run "):]
            break
    end = err_idx + 1
    while end < len(lines) and lines[end].startswith("##[error]"):
        end += 1
    return title or "failed step", lines[start:end]


_PATHS = [(re.compile(r"/home/[^/\s]+/actions-runner/_work/[^/\s]+/[^/\s]+/"), ""),   # the checkout
          (re.compile(r"/[^\s\"']*/lib/python3\.\d+/"), "…/")]                            # Python's own files


_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def _clean(ln: str) -> str:
    ln = _ANSI.sub("", ln)
    for rx, rep in _PATHS:
        ln = rx.sub(rep, ln)
    if ln.startswith("##[group]"):
        return "▸ " + ln[len("##[group]"):]
    if ln.startswith("##[endgroup]"):
        return ""
    if ln.startswith("##[error]"):
        return "❗ " + ln[len("##[error]"):]
    if ln.startswith("##[warning]"):
        return "⚠ " + ln[len("##[warning]"):]
    return ln


def summarize(section: list[str], budget: int = 2400) -> tuple[list[str], list[str]]:
    """(highlights: FAIL/ERROR lines, tail: the last lines) — both redacted, short, within budget chars."""
    body = [redact(_clean(ln)) for ln in section]
    body = [ln for ln in body if ln.strip()]
    if budget <= 0:
        return [], []
    hl, seen = [], set()
    for ln in body[:-TAIL_LINES]:
        if _HIGHLIGHT.search(ln) and ln not in seen:
            seen.add(ln)
            hl.append(ln[:140])
    hl = hl[-8:]
    tail = [ln[:150] for ln in body[-TAIL_LINES:]]
    while tail and sum(len(x) + 1 for x in hl + tail) > budget:
        if len(hl) > 2:
            hl.pop(0)
        else:
            tail.pop(0)
    return hl, tail


# =============================================================
# 🖼 screens
# =============================================================
def _ts(iso: str) -> float | None:
    try:
        return datetime.fromisoformat((iso or "").replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def ago(iso: str, now: float | None = None) -> str:
    t = _ts(iso)
    if t is None:
        return "?"
    s = max(0, int((now or time.time()) - t))
    if s < 90:
        return "just now"
    if s < 3600:
        return f"{s // 60} min ago"
    if s < 48 * 3600:
        return f"{s // 3600} h ago"
    return f"{s // 86400} d ago"


def took(j: dict) -> str:
    a, b = _ts(j.get("started_at") or ""), _ts(j.get("completed_at") or "")
    if a is None:
        return ""
    s = int((b or time.time()) - a)
    if s < 0:
        return ""
    return f"{s // 60}m {s % 60:02d}s" if s >= 60 else f"{s}s"


def job_icon(j: dict) -> str:
    if j.get("status") == "in_progress":
        return "🔄"
    if j.get("status") in _WAITING:
        return "⏳"
    return ICONS.get(j.get("conclusion") or "", "➖")


def job_word(j: dict) -> str:
    if j.get("status") == "in_progress":
        return "running now"
    if j.get("status") in _WAITING:
        return "waiting"
    return (j.get("conclusion") or "?").replace("_", " ")


def runner_dot(r: dict) -> str:
    if r.get("status") != "online":
        return "⚪"
    return "🟠" if r.get("busy") else "🟢"


def _labels(r: dict) -> str:
    names = [lb.get("name", "") for lb in r.get("labels") or []]
    custom = [n for n in names if n and n.lower() not in {"self-hosted", "linux", "windows", "macos", "x64", "arm64", "arm"}]
    return ", ".join(custom or names)


def _where(j: dict) -> str:
    if j.get("pr"):
        return f"PR #{j['pr']}"
    return j.get("head_branch") or ""


def _e(s) -> str:
    return html.escape(str(s or ""))


def _err_screen(e: GhError) -> tuple[str, InlineKeyboardMarkup]:
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔄 Try again", callback_data="gr:ls")]])
    if e.kind == "token":
        return "🏃 /ghr needs a GitHub token.\n" + SETUP_HELP, kb
    if e.kind == "perm":
        return (f"🏃 GitHub refused the bot's token ({_e(redact(str(e)))[:120]}).\n" + SETUP_HELP), kb
    return f"🏃 Couldn't read GitHub: {_e(redact(str(e)))[:200]}", kb


def list_screen(data: dict) -> tuple[str, InlineKeyboardMarkup]:
    runners = data["runners"]
    if not runners:
        return ("🏃 <b>Self-hosted runners</b>\nThis repo has no self-hosted runners.",
                InlineKeyboardMarkup([[InlineKeyboardButton("🔄 Refresh", callback_data="gr:ls")]]))
    online = sum(1 for r in runners if r.get("status") == "online")
    busy = sum(1 for r in runners if r.get("status") == "online" and r.get("busy"))
    lines = [f"🏃 <b>Self-hosted runners</b> · {online}/{len(runners)} online" + (f" · {busy} busy" if busy else ""),
             "<i>🟢 idle · 🟠 busy · ⚪ offline</i>", ""]
    for r in runners:
        state = "offline" if r.get("status") != "online" else ("busy" if r.get("busy") else "idle")
        lab = _labels(r)
        lines.append(f"{runner_dot(r)} <b>{_e(r.get('name'))}</b> · {state}" + (f" · <code>{_e(lab)}</code>" if lab else ""))
        jobs = data["jobs"].get(r.get("name") or "")
        if jobs:
            j = jobs[0]
            where = _where(j)
            lines.append(f"    {job_icon(j)} {_e(j.get('workflow_name') or '')} › {_e(j.get('name'))}"
                         + (f" · {_e(where)}" if where else "") + f" · {ago(_when(j))}")
        else:
            lines.append(f"    <i>no job in the last {data['runs']} runs</i>")
    lines += ["", "<i>Tap a runner for its latest run and logs.</i>"]
    text = "\n".join(lines)
    if len(text) > 4000:
        text = text[:3990] + "…"
    buttons = [InlineKeyboardButton(f"{runner_dot(r)} {(r.get('name') or '?')[:28]}",
                                    callback_data=f"gr:r:{int(r['id'])}") for r in runners[:60]]
    rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    rows.append([InlineKeyboardButton("🔄 Refresh", callback_data="gr:ls")])
    return text, InlineKeyboardMarkup(rows)


def job_block(j: dict, log_text: str | None, log_err: str = "", budget: int = 2400) -> list[str]:
    """The job's lines; for a failed job, the failed step and its log tail."""
    out = [f"{job_icon(j)} <b>{_e(j.get('workflow_name') or '')} › {_e(j.get('name'))}</b>: {_e(job_word(j))}"]
    where = _where(j)
    if where or j.get("run_title"):
        out.append(f"🌿 {_e(where)}" + (f" · {_e(j['run_title'][:80])}" if j.get("run_title") else ""))
    meta = f"🕘 {ago(_when(j))}"
    if took(j):
        meta += f" · took {took(j)}"
    if j.get("event"):
        meta += f" · {_e(j['event'])}"
    out.append(meta)
    if j.get("conclusion") not in ("failure", "timed_out", "startup_failure", "cancelled"):
        return out
    bad = [s for s in j.get("steps") or [] if s.get("conclusion") in ("failure", "timed_out", "cancelled")]
    if bad:
        out.append("💥 Failed step: " + ", ".join(f"<b>{_e(s.get('name'))}</b>" for s in bad[:3]))
    if log_text is None:
        if log_err:
            out.append(f"<i>Log: {_e(log_err)}</i>")
        return out
    title, section = failed_section(log_text, bad[0].get("name", "") if bad else "")
    hl, tail = summarize(section, budget)
    if hl:
        out.append("<b>Errors</b>\n<pre>" + _e("\n".join(hl)) + "</pre>")
    if tail:
        out.append(f"<b>End of {_e(title[:60])}</b>\n<pre>" + _e("\n".join(tail)) + "</pre>")
    return out


def runner_screen(r: dict, jobs: list[dict], job: dict | None, log_text: str | None, log_err: str = "",
                  scanned: int = 0) -> tuple[str, InlineKeyboardMarkup]:
    state = "offline" if r.get("status") != "online" else ("busy" if r.get("busy") else "idle")
    head = [f"{runner_dot(r)} <b>{_e(r.get('name'))}</b> · {state}",
            f"<i>{_e(r.get('os') or '')}" + (f" · {_e(_labels(r))}" if _labels(r) else "") + "</i>", ""]
    rid = int(r["id"])
    rows = []
    body: list[str] = []
    if job is None:
        head.append(f"<i>No job on this runner in the last {max(scanned, DEEP_RUNS)} workflow runs.</i>")
    else:
        if jobs and job.get("id") != jobs[0].get("id"):
            head.append("<i>An earlier job (not the latest):</i>")
        for budget in (2400, 1500, 700, 0):        # the log tail is the part that can grow
            body = job_block(job, log_text, log_err, budget)
            if len("\n".join(head + body)) <= 4000:
                break
        act = []
        if log_text is not None:
            act.append(InlineKeyboardButton("📄 Step log (file)", callback_data=f"gr:f:{int(job['id'])}"))
        if (job.get("html_url") or "").startswith("https://github.com/"):
            act.append(InlineKeyboardButton("🌐 On GitHub", url=job["html_url"]))
        if act:
            rows.append(act)
    earlier = [j for j in jobs if job is None or j.get("id") != job.get("id")][:EARLIER_MAX]
    rows += [[InlineKeyboardButton(f"{job_icon(j)} {(j.get('workflow_name') or '')[:24]} › "
                                   f"{(j.get('name') or '')[:20]} · {ago(_when(j))}",
                                   callback_data=f"gr:j:{rid}:{int(j['id'])}")] for j in earlier]
    rows.append([InlineKeyboardButton("🔄 Refresh", callback_data=f"gr:rr:{rid}"),
                 InlineKeyboardButton("⬅️ All runners", callback_data="gr:lc")])
    text = "\n".join(head + body)
    if len(text) > 4000:
        text = "\n".join(head + body[:3])
    return text, InlineKeyboardMarkup(rows)


def _find_runner(data: dict, rid: int) -> dict:
    for r in data["runners"]:
        if int(r.get("id") or 0) == rid:
            return r
    return api(f"actions/runners/{rid}")


def _load_log(job: dict) -> tuple[str | None, str]:
    if job.get("conclusion") not in ("failure", "timed_out", "startup_failure", "cancelled"):
        return None, ""
    try:
        return job_log(int(job["id"])), ""
    except GhError as e:
        if e.kind == "gone":
            return None, "GitHub no longer has it (logs are kept 90 days at most)"
        if e.kind == "perm":
            return None, "the token can't read logs: it needs Actions: Read-only"
        return None, redact(str(e))[:150]


def runner_view(rid: int, job_id: int | None = None, force: bool = False) -> tuple[str, InlineKeyboardMarkup]:
    try:
        data = scan(force=force)
        r = _find_runner(data, rid)
        jobs = jobs_for(r.get("name") or "", data)
        job = None
        if job_id:
            job = next((j for j in jobs if int(j.get("id") or 0) == job_id), None) or get_job(job_id)
            if job.get("runner_name") and job.get("runner_name") != r.get("name"):
                job = None
        elif jobs:
            job = jobs[0]
        log_text, log_err = _load_log(job) if job else (None, "")
        return runner_screen(r, jobs, job, log_text, log_err, data["runs"])
    except GhError as e:
        return _err_screen(e)


def list_view(force: bool) -> tuple[str, InlineKeyboardMarkup]:
    try:
        return list_screen(scan(force=force))
    except GhError as e:
        return _err_screen(e)


def step_file(job_id: int) -> tuple[bytes, str] | str:
    """(file bytes, file name) with the failed step's log, or why not."""
    try:
        job = get_job(job_id)
        log = job_log(job_id)
    except GhError as e:
        return _err_screen(e)[0] if e.kind in ("token", "perm") else f"Couldn't get the log: {_e(redact(str(e)))[:150]}"
    bad = [s for s in job.get("steps") or [] if s.get("conclusion") in ("failure", "timed_out", "cancelled")]
    title, section = failed_section(log, bad[0].get("name", "") if bad else "")
    body = redact("\n".join(_clean(ln) for ln in section)).encode("utf-8", "replace")[-FILE_MAX_BYTES:]
    head = (f"{job.get('workflow_name', '')} > {job.get('name', '')} on {job.get('runner_name', '')}\n"
            f"step: {title}\n{job.get('html_url', '')}\n\n").encode()
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", f"{job.get('runner_name', 'runner')}-{job_id}")[:60]
    return head + body, f"{safe}.txt"


# =============================================================
# 🤖 Telegram
# =============================================================
def _is_owner(update: Update) -> bool:
    u = update.effective_user
    return bool(OWNER_ID) and u is not None and u.id == OWNER_ID


async def ghr_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_owner(update):
        return
    msg = await update.message.reply_text("🏃 Reading your runners from GitHub…")
    text, kb = await asyncio.to_thread(list_view, True)
    await msg.edit_text(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)


async def _edit(q, text: str, kb) -> None:
    try:
        await q.edit_message_text(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
    except TelegramError as e:
        if "not modified" not in str(e).lower():
            raise


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not _is_owner(update):
        await q.answer()
        return
    parts = (q.data or "").split(":")
    kind = parts[1] if len(parts) > 1 else ""
    nums = [int(p) for p in parts[2:] if p.isdigit()]
    if kind in ("ls", "lc"):
        await q.answer()
        if kind == "ls":
            await _edit(q, "🏃 Reading your runners from GitHub…", None)
        text, kb = await asyncio.to_thread(list_view, kind == "ls")
        await _edit(q, text, kb)
        return
    if kind in ("r", "rr") and len(nums) == 1:
        await q.answer("Reading the latest run…")
        text, kb = await asyncio.to_thread(runner_view, nums[0], None, kind == "rr")
        await _edit(q, text, kb)
        return
    if kind == "j" and len(nums) == 2:
        await q.answer("Reading that run…")
        text, kb = await asyncio.to_thread(runner_view, nums[0], nums[1], False)
        await _edit(q, text, kb)
        return
    if kind == "f" and len(nums) == 1:
        await q.answer("Getting the log…")
        res = await asyncio.to_thread(step_file, nums[0])
        if isinstance(res, str):
            await q.message.reply_text(res, parse_mode="HTML")
            return
        data, name = res
        await q.message.reply_document(InputFile(io.BytesIO(data), filename=name),
                                       caption="📄 Failed step log (secrets hidden)")
        return
    await q.answer()


def register(app) -> None:
    app.add_handler(CommandHandler("ghr", ghr_cmd))
    app.add_handler(CallbackQueryHandler(on_button, pattern=r"^gr:"))
