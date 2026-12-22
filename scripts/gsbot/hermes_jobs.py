"""
🧾 hermes_jobs.py — every Hermes request saved as a job file, so long work survives a restart
=================================================================
hermes.py writes one small JSON file per request to HERMES_JOBS_DIR (default
scripts/gsbot/hermes_jobs/, git-ignored) when you send it, and updates it as Hermes works:

  queued → running → done | failed | canceled
                  ↘ waiting (Hermes asked for ✅ Allow or a reply) → running …
  interrupted: the bot restarted and the job couldn't be picked up again (🔁 Retry in /hermes jobs)

The file holds what is needed to carry on after a bot restart: the message to send,
the kagent task id (the task keeps running on the PC while the bot is down), the
conversation, the agent, and the Telegram progress message. hermes.resume_jobs() reads
them back at start-up. No Telegram code here: this module is plain storage, so it is
easy to test.

Env
  HERMES_JOBS_DIR   where the job files go (default: hermes_jobs next to this file)
  HERMES_JOBS_KEEP  finished jobs kept (default 50; the oldest are deleted)
  HERMES_JOBS_KEEP_DAYS  finished jobs older than this are deleted too (default 7, 0 = no limit)
"""
from __future__ import annotations

import json
import os
import secrets
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
DIR = os.environ.get("HERMES_JOBS_DIR", "").strip() or os.path.join(_HERE, "hermes_jobs")
KEEP = int(os.environ.get("HERMES_JOBS_KEEP", "50") or "50")
KEEP_DAYS = float(os.environ.get("HERMES_JOBS_KEEP_DAYS", "7") or "7")

ACTIVE = ("queued", "running", "waiting")
FINAL = ("done", "failed", "canceled", "interrupted")
ICON = {"queued": "⏳", "running": "⚙️", "waiting": "✋", "done": "✅", "failed": "⚠️",
        "canceled": "✖️", "interrupted": "💤"}


def _path(job_id: str) -> str:
    return os.path.join(DIR, f"{job_id}.json")


def _valid_id(job_id: str) -> bool:
    return bool(job_id) and job_id.isalnum() and len(job_id) <= 16


def save(job: dict) -> dict:
    """Write the job atomically (a crash mid-write never leaves half a file)."""
    os.makedirs(DIR, exist_ok=True)
    job["updated"] = time.time()
    tmp = _path(job["id"]) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(job, f, ensure_ascii=False, default=str)
    os.replace(tmp, _path(job["id"]))
    return job


def create(chat_id: int, text: str, msg: dict | None, agent: str, source: str = "chat") -> dict:
    job_id = secrets.token_hex(3)
    while os.path.exists(_path(job_id)):
        job_id = secrets.token_hex(3)
    now = time.time()
    job = {"id": job_id, "chat_id": chat_id, "text": (text or "")[:4000], "msg": msg,
           "agent": agent, "source": source, "state": "queued", "created": now,
           "started": None, "finished": None, "task_id": None, "ctx": None,
           "progress_msg": None, "steps": [], "result": "", "error": "", "turns": 0}
    save(job)
    prune()
    return job


def get(job_id: str) -> dict | None:
    if not _valid_id(job_id or ""):
        return None
    try:
        with open(_path(job_id), encoding="utf-8") as f:
            job = json.load(f)
        return job if isinstance(job, dict) and job.get("id") == job_id else None
    except (OSError, ValueError):
        return None


def update(job_id: str | None, **fields) -> dict | None:
    """Change some fields of a job and save it. None if there's no such job."""
    if not job_id:
        return None
    job = get(job_id)
    if job is None:
        return None
    if fields.get("state") == "running" and not job.get("started"):
        fields.setdefault("started", time.time())
    if fields.get("state") in FINAL:
        fields.setdefault("finished", time.time())
    job.update(fields)
    return save(job)


def all_jobs() -> list[dict]:
    """Every job, newest first."""
    out = []
    try:
        names = os.listdir(DIR)
    except OSError:
        return []
    for n in names:
        if n.endswith(".json"):
            j = get(n[:-5])
            if j:
                out.append(j)
    out.sort(key=lambda j: j.get("created") or 0, reverse=True)
    return out


def active() -> list[dict]:
    return [j for j in all_jobs() if j.get("state") in ACTIVE]


def _ended(job: dict) -> float:
    return job.get("finished") or job.get("updated") or job.get("created") or 0


def prune(keep: int | None = None, days: float | None = None, now: float | None = None) -> int:
    """Delete finished jobs beyond the newest `keep` and those that ended more than `days` ago.
    Active jobs are never deleted."""
    keep = KEEP if keep is None else keep
    days = KEEP_DAYS if days is None else days
    cutoff = (now or time.time()) - days * 86400 if days > 0 else None
    done = [j for j in all_jobs() if j.get("state") in FINAL]
    gone = 0
    for i, j in enumerate(done):
        if i < keep and (cutoff is None or _ended(j) >= cutoff):
            continue
        try:
            os.remove(_path(j["id"]))
            gone += 1
        except OSError:
            pass
    return gone


def clear_finished() -> int:
    """🧹 in /hermes jobs: delete every finished job (active ones stay)."""
    return prune(keep=0, days=0)


def recent(now: float | None = None, hours: float = 24) -> list[dict]:
    """What /hermes jobs shows by default: your own requests that are still active or ended in the
    last `hours`. Alerts (Hermes's own investigations) and older jobs are left out."""
    cutoff = (now or time.time()) - hours * 3600
    return [j for j in all_jobs() if j.get("source", "chat") == "chat"
            and (j.get("state") in ACTIVE or _ended(j) >= cutoff)]


def ago(ts: float | None, now: float | None = None) -> str:
    if not ts:
        return "?"
    s = max(0, int((now or time.time()) - ts))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    if s < 86400:
        return f"{s // 3600}h {s % 3600 // 60}m"
    return f"{s // 86400}d"


def line(job: dict, now: float | None = None) -> str:
    """One line for /hermes jobs."""
    st = job.get("state", "?")
    t = " ".join(str(job.get("text") or "").split())
    t = t if len(t) <= 60 else t[:59] + "…"
    if st == "running":
        when = f"running {ago(job.get('started') or job.get('created'), now)}"
    elif st in ("queued", "waiting"):
        when = f"{st} {ago(job.get('updated') or job.get('created'), now)}"
    elif job.get("started") and job.get("finished"):
        when = f"{st} in {ago(job['started'], job['finished'])} · {ago(job['finished'], now)} ago"
    else:
        when = f"{st} {ago(job.get('finished') or job.get('updated'), now)} ago"
    return f"{ICON.get(st, '•')} #{job.get('id')} · {when}\n    {t or '(no text)'}"
