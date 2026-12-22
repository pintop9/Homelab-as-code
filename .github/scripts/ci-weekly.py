#!/usr/bin/env python3
"""One short CI health message a week, on Telegram (.github/workflows/ci-weekly.yml).

What it covers, for the last CI_WEEKLY_DAYS (7) days:
  - PRs the merge gate is holding now: open PRs whose newest gate verdict is "not merged" (with its reason),
    and open PRs that have had no verdict for a day
  - checks that keep failing: workflows whose finished runs failed at least CI_WEEKLY_MIN_FAILS (3) times,
    and at least half the time or that many times in a row; a PR counts once, at its newest run
    (CI_WEEKLY_IGNORE lists workflows to leave out)
  - optional PC checks the gate skipped because the PC was off (from its "Merged automatically" comments)
  - runners that went quiet: the runner list API needs an admin token, so this reads the jobs of the newest
    CI_WEEKLY_JOB_RUNS (150) runs instead. A runner group (its runs-on label) is quiet when jobs that asked
    for it waited CI_WEEKLY_WAIT_MINUTES (30) or more and got no runner after its last job
  - Codex: "@codex review" asks, usage-limit notices, reviews on the Pi (Codex or Claude), CODEX_GITHUB
  - GitHub's own runners: HOSTED_CI (off while GitHub refuses jobs for billing; scripts/ci_switch.py)
Reads GitHub only (gh api, the workflow's token); no model, nothing paid.

Env: GH_TOKEN REPO, optional TELEGRAM_BOT_TOKEN TELEGRAM_CHAT_ID (without them it only prints),
     DRY_RUN=1 (print, don't send), CODEX_GITHUB, HOSTED_CI, REPORT_TZ (default UTC),
     CI_WEEKLY_DAYS, CI_WEEKLY_MIN_FAILS, CI_WEEKLY_JOB_RUNS, CI_WEEKLY_WAIT_MINUTES, CI_WEEKLY_IGNORE
     (comma-separated workflow names; default "GitHub runners probe,ci-weekly").
Stdlib only: it runs on the Pi's gate runner straight from main.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import subprocess
import sys
import urllib.parse
import urllib.request
from collections import Counter, defaultdict

GATE_BOT = "github-actions[bot]"
CODEX_BOT = "chatgpt-codex-connector[bot]"
HELD_RE = re.compile(r"^@\S+ \*\*AI review gate: not merged\.\*\* ?(.*)")
MERGED_PREFIX = "✅ **Merged automatically**"
SKIP_RE = re.compile(r"Skipped \(the PC's runners didn't start them[^)]*\): (.*?)\. They run")
ASK_RE = re.compile(r"^\s*@codex\s+review", re.I)
CODEX_LIMIT_TEXT = "reached your Codex usage limits"
BACKUP_RE = re.compile(r"^<!-- (codex|claude)-backup-review:v1 sha=\S+ verdict=(\w+) -->")
FAILED = {"failure", "timed_out", "startup_failure"}
FINISHED = FAILED | {"success"}
NOT_RUN = {"skipped", "action_required"}
NO_JOB_SECONDS = 10
HOSTED_PREFIXES = ("ubuntu-", "windows-", "macos-")
HOSTED_GROUP = "GitHub's runners"
PLAIN_LABELS = {"self-hosted", "linux", "x64", "arm64", "arm", "windows", "macos"}
MAX_LIST = 5


def env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


def parse_time(s: str | None) -> dt.datetime | None:
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None


def gh(path: str):
    p = subprocess.run(["gh", "api", "-H", "Accept: application/vnd.github+json", path],
                       capture_output=True, text=True, timeout=60)
    if p.returncode != 0:
        raise RuntimeError(p.stderr.strip()[:200] or f"gh api {path} failed")
    return json.loads(p.stdout) if p.stdout.strip() else None


def pages(get, path: str, key: str | None = None, limit: int = 10):
    sep = "&" if "?" in path else "?"
    for page in range(1, limit + 1):
        data = get(f"{path}{sep}per_page=100&page={page}") or ([] if key is None else {})
        items = data.get(key) or [] if key else data
        yield from items
        if len(items) < 100:
            break


def pr_number(comment: dict) -> int:
    return int(comment["issue_url"].rstrip("/").rsplit("/", 1)[1])


# ---- reading GitHub -------------------------------------------------------------------------------

def fetch_runs(get, repo: str, since: dt.datetime, now: dt.datetime) -> list[dict]:
    """Every workflow run created since `since`. One query per day: a query lists at most 1000 runs."""
    runs, seen = [], set()
    day = since.date()
    while day <= now.date():
        for r in pages(get, f"repos/{repo}/actions/runs?created={day.isoformat()}", "workflow_runs"):
            if r["id"] not in seen and parse_time(r["created_at"]) >= since:
                seen.add(r["id"])
                runs.append(r)
        day += dt.timedelta(days=1)
    return runs


def fetch_comments(get, repo: str, since: dt.datetime) -> list[dict]:
    """PR and issue comments created since `since` (the API's `since` is about updates, so filter again)."""
    stamp = since.strftime("%Y-%m-%dT%H:%M:%SZ")
    return [c for c in pages(get, f"repos/{repo}/issues/comments?since={stamp}", limit=30)
            if parse_time(c["created_at"]) >= since]


# ---- what the numbers say (pure; tested in scripts/tests/test_ci_weekly.py) -----------------------

def quick_failure(r: dict) -> bool:
    """Failed within seconds of starting: either GitHub refused to start it, or a very light check failed fast."""
    start, end = parse_time(r.get("run_started_at") or r.get("created_at")), parse_time(r.get("updated_at"))
    return r.get("conclusion") == "failure" and bool(start and end) and (end - start).total_seconds() <= NO_JOB_SECONDS


def mark_jobless(get, repo: str, runs: list[dict], limit: int = 300) -> int:
    """Look at the jobs of each quick failure, and mark the runs that had none: GitHub never started them
    (seen on bot-opened docs PRs and during billing stops). A quick failure that ran a job stays a failure."""
    marked = 0
    for r in [r for r in runs if quick_failure(r)][:limit]:
        data = get(f"repos/{repo}/actions/runs/{r['id']}/jobs?per_page=1")
        # only a clear "0 jobs" counts: an empty or odd answer leaves the run counted as a failure
        if isinstance(data, dict) and data.get("total_count") == 0:
            r["no_jobs"] = True
            marked += 1
    return marked


def never_started(r: dict) -> bool:
    """A run that ran no job isn't a failing check, so it isn't counted."""
    return r.get("conclusion") == "startup_failure" or bool(r.get("no_jobs"))


def failing_workflows(runs: list[dict], ignore: set[str], min_fails: int) -> list[dict]:
    """Workflows that failed at least `min_fails` times and at least half the time, or that many times in a row.
    Each PR counts once (its newest finished run); every other run (main, schedule, manual) counts on its own."""
    by = defaultdict(dict)
    for r in sorted(runs, key=lambda r: r["created_at"]):
        if r.get("name") in ignore or r.get("conclusion") not in FINISHED or never_started(r):
            continue
        # a PR counts once, at its newest run: ten pushes to one broken branch are one failure
        key = f"pr:{r.get('head_branch')}" if str(r.get("event", "")).startswith("pull_request") else r["id"]
        by[r["name"]].pop(key, None)
        by[r["name"]][key] = r
    out = []
    for name, latest in by.items():
        rs = sorted(latest.values(), key=lambda r: r["created_at"])
        failed = streak = longest = 0
        for r in rs:
            if r["conclusion"] in FAILED:
                failed += 1
                streak += 1
                longest = max(longest, streak)
            else:
                streak = 0
        if failed >= min_fails and (failed * 2 >= len(rs) or longest >= min_fails):
            out.append({"name": name, "failed": failed, "total": len(rs), "longest": longest, "now": streak})
    return sorted(out, key=lambda w: (-w["now"], -w["failed"], w["name"]))


def runner_group(labels: list[str]) -> str:
    if any(l.startswith(HOSTED_PREFIXES) for l in labels):
        return HOSTED_GROUP
    rest = [l for l in labels if l.lower() not in PLAIN_LABELS]
    return rest[-1] if rest else (",".join(labels) or "?")


def runner_health(jobs: list[dict], now: dt.datetime, wait_minutes: int) -> dict[str, dict]:
    """Per runner group: when it last started a job, and how many jobs waited for it in vain after that."""
    groups: dict[str, dict] = defaultdict(lambda: {"last": None, "names": set(), "waiting": []})
    for j in jobs:
        g = groups[runner_group(j.get("labels") or [])]
        if j.get("runner_name"):
            started = parse_time(j.get("started_at")) or parse_time(j.get("created_at"))
            if g["last"] is None or started > g["last"]:
                g["last"] = started
            g["names"].add(j["runner_name"])
            continue
        created = parse_time(j.get("created_at"))
        if created is None:
            continue
        # never got a runner although it waited long enough (a job cancelled after a few seconds by a newer
        # push, or skipped by its `if:`, says nothing about the runner)
        ended = parse_time(j.get("completed_at")) if j.get("status") == "completed" else now
        if j.get("conclusion") != "skipped" and ended and ended - created >= dt.timedelta(minutes=wait_minutes):
            g["waiting"].append(created)
    out = {}
    for name, g in groups.items():
        waiting = [t for t in g["waiting"] if g["last"] is None or t > g["last"]]
        out[name] = {"last": g["last"], "names": sorted(g["names"]), "waiting": len(waiting),
                     "waiting_since": min(waiting) if waiting else None}
    return out


def fetch_jobs(get, repo: str, runs: list[dict], budget: int) -> tuple[list[dict], dt.datetime | None]:
    """Jobs of the newest `budget` runs that ran or wait to run. Returns them and the oldest run read."""
    cand = sorted((r for r in runs if r.get("conclusion") not in NOT_RUN),
                  key=lambda r: r["created_at"], reverse=True)[:budget]
    jobs = []
    for r in cand:
        jobs.extend(pages(get, f"repos/{repo}/actions/runs/{r['id']}/jobs?filter=latest", "jobs", limit=2))
    return jobs, (parse_time(cand[-1]["created_at"]) if cand else None)


def gate_comment_stats(comments: list[dict]) -> dict:
    merged, skipped_prs, skipped = set(), set(), Counter()
    asks, ask_prs, limit_prs, backups = 0, set(), set(), Counter()
    for c in comments:
        body = c.get("body") or ""
        who = (c.get("user") or {}).get("login", "")
        n = pr_number(c)
        if who == GATE_BOT and body.startswith(MERGED_PREFIX):
            merged.add(n)
            m = SKIP_RE.search(body)
            if m:
                skipped_prs.add(n)
                skipped.update(re.findall(r"`([^`]+)`", m.group(1)) or [m.group(1)])
        if ASK_RE.match(body):
            asks += 1
            ask_prs.add(n)
        if who == CODEX_BOT and CODEX_LIMIT_TEXT in body:
            limit_prs.add(n)
        m = BACKUP_RE.match(body)
        if m:
            backups[(m.group(1), m.group(2))] += 1
    return {"merged": len(merged), "skipped_prs": len(skipped_prs), "skipped": skipped, "asks": asks,
            "ask_prs": len(ask_prs), "limit_prs": len(limit_prs), "backups": backups}


def gate_verdict(comments: list[dict]) -> tuple[str, str, dt.datetime | None]:
    """The newest gate verdict on a PR: ("held", reason, when), ("merged", "", when) or ("none", "", None)."""
    for c in sorted(comments, key=lambda c: c["created_at"], reverse=True):
        if (c.get("user") or {}).get("login") != GATE_BOT:
            continue
        body = c.get("body") or ""
        m = HELD_RE.match(body)
        if m:
            reason = re.sub(r"[*`]", "", m.group(1).splitlines()[0] if m.group(1) else "").strip()
            return "held", (reason[:90] + "…" if len(reason) > 90 else reason), parse_time(c["created_at"])
        if body.startswith(MERGED_PREFIX):
            return "merged", "", parse_time(c["created_at"])
    return "none", "", None


def open_prs(get, repo: str, now: dt.datetime) -> tuple[list[dict], list[dict]]:
    held, waiting = [], []
    for pr in pages(get, f"repos/{repo}/pulls?state=open"):
        if pr.get("draft"):
            continue
        comments = list(pages(get, f"repos/{repo}/issues/{pr['number']}/comments", limit=5))
        verdict, reason, when = gate_verdict(comments)
        item = {"number": pr["number"], "title": pr["title"], "reason": reason, "when": when}
        if verdict == "held":
            held.append(item)
        elif verdict == "none" and now - parse_time(pr["created_at"]) >= dt.timedelta(days=1):
            waiting.append(item)
    return held, waiting


# ---- the message ----------------------------------------------------------------------------------

def fmt_time(t: dt.datetime, tz) -> str:
    return t.astimezone(tz).strftime("%a %b %d %H:%M").replace(" 0", " ")


def pl(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def short(title: str, n: int = 50) -> str:
    return title if len(title) <= n else title[:n].rsplit(" ", 1)[0] + "…"


def more(items: list[str], shown: int = MAX_LIST) -> list[str]:
    return items[:shown] + ([f"…and {len(items) - shown} more"] if len(items) > shown else [])


def build_message(d: dict, tz) -> str:
    start, end = d["since"].astimezone(tz), d["now"].astimezone(tz)
    lines = [f"📊 Weekly CI health, {start:%b %d}–{end:%b %d}".replace(" 0", " ")]
    errors = d.get("errors", [])

    if "held" in d:
        stats = d.get("stats")
        head = f"The gate merged {pl(stats['merged'], 'PR')} by itself. " if stats else ""
        if d["held"]:
            lines += ["", f"🔒 {head}Held now ({len(d['held'])}):"]
            lines += more([f"- #{p['number']} {short(p['title'])}: {p['reason'] or 'see its gate comment'}"
                           for p in d["held"]])
        else:
            lines += ["", f"🔒 {head}No PR is held."]
        if d["waiting"]:
            lines.append("⏳ Open a day or more with no gate verdict: "
                         + ", ".join(f"#{p['number']}" for p in d["waiting"][:10]))

    if "failing" in d:
        now_failing = [w for w in d["failing"] if w["now"]]
        recovered = sorted((w for w in d["failing"] if not w["now"]), key=lambda w: (-w["longest"], -w["failed"]))
        lines.append("")
        if now_failing:
            lines.append("❌ Failing now:")
            lines += more([f"- {w['name']}: " + ("its last run failed" if w["now"] == 1 else f"its last {w['now']} runs failed") + f" ({w['failed']} of {w['total']} this week)"
                           for w in now_failing])
        else:
            lines.append("✅ No check is failing now.")
        if recovered:
            lines.append("Failed often this week, passing again now: " + ", ".join(
                f"{w['name']} ({w['longest']} in a row)" if w["longest"] >= 2 else f"{w['name']} ({w['failed']}×)"
                for w in recovered[:MAX_LIST]) + (f" and {len(recovered) - MAX_LIST} more" if len(recovered) > MAX_LIST else ""))

    stats = d.get("stats")
    if stats:
        if stats["skipped_prs"]:
            names = ", ".join(f"{n} ×{c}" for n, c in stats["skipped"].most_common())
            lines += ["", f"⏭ PC checks skipped (PC off) on {pl(stats['skipped_prs'], 'merged PR')}: {names}"]
        else:
            lines += ["", "⏭ No PC check was skipped."]

    if "runners" in d:
        r = d["runners"]
        quiet = [(n, g) for n, g in sorted(r.items()) if g["waiting"] and n != HOSTED_GROUP]
        active = [n for n, g in sorted(r.items()) if not g["waiting"] and g["last"] and n != HOSTED_GROUP]
        lines.append("")
        if quiet:
            lines.append("🖥 Runners gone quiet:")
            for n, g in quiet:
                last = f"last job {fmt_time(g['last'], tz)}" if g["last"] else "no job ran in the runs read"
                lines.append(f"- {n}: {pl(g['waiting'], 'job')} got no runner since "
                             f"{fmt_time(g['waiting_since'], tz)} ({last})")
            if active:
                lines.append("Working: " + ", ".join(active))
        else:
            lines.append("🖥 Runners: all answered" + (f" ({', '.join(active)})" if active else "") + ".")
    if d.get("hosted_ci") == "off":
        lines.append("GitHub's own runners are off (billing), so their checks run on the PC.")

    if stats:
        parts = []
        if stats["asks"]:
            parts.append(f"asked {pl(stats['asks'], 'time')} on {pl(stats['ask_prs'], 'PR')}")
        else:
            parts.append("not asked")
        if stats["limit_prs"]:
            parts.append(f"hit its usage limit on {pl(stats['limit_prs'], 'PR')}")
        pi = []
        for who in ("codex", "claude"):
            total = sum(c for (w, _), c in stats["backups"].items() if w == who)
            if total:
                clean = stats["backups"].get((who, "clean"), 0)
                pi.append(f"{who.capitalize()} {total} ({clean} clean)")
        if pi:
            parts.append("reviews on the Pi: " + ", ".join(pi))
        line = "🤖 Codex: " + "; ".join(parts) + "."
        if d.get("codex_github") == "off":
            line += " Codex on GitHub is off now (at its limit)."
        lines += ["", line]

    if errors:
        lines += ["", "⚠️ Couldn't read: " + "; ".join(errors)]
    return "\n".join(lines)[:4000]


def send_telegram(text: str) -> bool:
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN", ""), os.environ.get("TELEGRAM_CHAT_ID", "")
    if not token or not chat:
        print("::warning::Telegram secrets not set; the message is only in the log.")
        return False
    data = urllib.parse.urlencode({"chat_id": chat, "text": text, "disable_web_page_preview": "true"}).encode()
    try:
        with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data, timeout=20) as r:
            return r.status == 200
    except Exception as e:  # never print the URL: it holds the token
        print(f"::warning::Telegram message failed ({type(e).__name__})")
        return False


def collect(get, repo: str, now: dt.datetime) -> dict:
    days = env_int("CI_WEEKLY_DAYS", 7)
    since = now - dt.timedelta(days=days)
    ignore = {s.strip() for s in os.environ.get("CI_WEEKLY_IGNORE", "GitHub runners probe,ci-weekly").split(",")
              if s.strip()}
    d = {"since": since, "now": now, "errors": [],
         "codex_github": os.environ.get("CODEX_GITHUB", "").strip().lower(),
         "hosted_ci": os.environ.get("HOSTED_CI", "").strip().lower()}

    def attempt(what, fn):
        try:
            return fn()
        except Exception as e:
            print(f"::warning::{what}: {e}", file=sys.stderr)
            d["errors"].append(what)
            return None

    res = attempt("open PRs", lambda: open_prs(get, repo, now))
    if res is not None:
        d["held"], d["waiting"] = res
    comments = attempt("PR comments", lambda: fetch_comments(get, repo, since))
    if comments is not None:
        d["stats"] = gate_comment_stats(comments)
    runs = attempt("workflow runs", lambda: fetch_runs(get, repo, since, now))
    if runs is not None:
        attempt("runs that never started", lambda: mark_jobless(get, repo, runs))
        d["failing"] = failing_workflows(runs, ignore, env_int("CI_WEEKLY_MIN_FAILS", 3))
        jobs = attempt("jobs", lambda: fetch_jobs(get, repo, runs, env_int("CI_WEEKLY_JOB_RUNS", 150)))
        if jobs is not None:
            d["runners"] = runner_health(jobs[0], now, env_int("CI_WEEKLY_WAIT_MINUTES", 30))
    return d


def report_tz():
    name = os.environ.get("REPORT_TZ", "").strip()
    if name:
        try:
            from zoneinfo import ZoneInfo
            return ZoneInfo(name)
        except Exception:
            print(f"::warning::Unknown REPORT_TZ {name!r}; using UTC.")
    return dt.timezone.utc


def main() -> int:
    repo = os.environ["REPO"]
    now = dt.datetime.now(dt.timezone.utc)
    text = build_message(collect(gh, repo, now), report_tz())
    print(text)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write("```\n" + text + "\n```\n")
    if os.environ.get("DRY_RUN", "").lower() in ("1", "true", "yes"):
        print("Dry run: not sent.")
        return 0
    send_telegram(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
