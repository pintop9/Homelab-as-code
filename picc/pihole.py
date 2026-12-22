"""Pi-hole v6: blocklists, your blocked/allowed domains, top blocked, and "why is this blocked?".

How picc talks to Pi-hole, with nothing to set up:
  It runs one small shell script inside the Pi-hole container (`docker exec pihole sh -c ...`). The
  script logs in to Pi-hole's own API on 127.0.0.1 with the CLI password Pi-hole keeps in
  /etc/pihole/cli_pw (the same way the `pihole` command does), makes the calls, and logs out again,
  so no API seat is left open. Like every other read, it is one shell string through the Runner, so
  it works over SSH later too.

The allowlist is read-only here, on purpose: picc shows your allowed domains but never adds, changes
or removes one. `api_call` refuses any write that isn't on the short list below, so no button, test
or future change can slip one through.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path

from .model import BAD, IDLE, OK, WARN

SEP = "@@PICC@@"

# Writes picc may make. Everything else (above all /domains/allow/..., allow-type lists, and the batch
# endpoints that could touch either) is refused before a command is even built.
_WRITE_OK = (
    re.compile(r"^/domains/deny/(exact|regex)(/[^?]*)?$"),
    re.compile(r"^/lists(/[^?]+)?\?type=block$"),
    re.compile(r"^/dns/blocking$"),
)


class AllowlistProtected(PermissionError):
    """picc never writes Pi-hole's allowlist (or anything else outside _WRITE_OK)."""


def api_call(method: str, path: str, body: dict | None = None) -> tuple[str, str, str]:
    """One API call as (method, path, json body). Writes outside _WRITE_OK raise."""
    method = method.upper()
    if method != "GET":
        if not any(p.match(path) for p in _WRITE_OK):
            raise AllowlistProtected(f"picc doesn't make this change: {method} {path}")
        # a body can move an entry to another list: only ever "deny" domains and "block" lists
        t = (body or {}).get("type")
        if path.startswith("/domains/") and t not in (None, "deny"):
            raise AllowlistProtected(f"picc doesn't make this change: {method} {path} type={t}")
        if path.startswith("/lists") and t not in (None, "block"):
            raise AllowlistProtected(f"picc doesn't make this change: {method} {path} type={t}")
    return method, path, json.dumps(body) if body is not None else ""


def recheck(calls) -> None:
    """Defence in depth: validate calls again right before they run."""
    for method, path, body in calls:
        api_call(method, path, json.loads(body) if body else None)


# The script that runs inside the container. Arguments: api base, then (method, path, body) triples.
SCRIPT = r'''api="$1"; shift
pw=$(cat /etc/pihole/cli_pw 2>/dev/null)
auth=$(curl -s -m 10 -X POST "$api/auth" -H 'Content-Type: application/json' --data "{\"password\":\"$pw\"}")
sid=$(printf '%s' "$auth" | sed -n 's/.*"sid":"\([^"]*\)".*/\1/p')
printf '%s' "$auth" | sed 's/"sid":"[^"]*"/"sid":"-"/; s/"csrf":"[^"]*"/"csrf":"-"/'
printf '\n@@PICC@@\n'
while [ $# -ge 3 ]; do
  if [ -n "$3" ]; then
    curl -s -m 60 -X "$1" -H "X-FTL-SID: $sid" -H 'Content-Type: application/json' --data "$3" -w '\nHTTP:%{http_code}' "$api$2"
  else
    curl -s -m 60 -X "$1" -H "X-FTL-SID: $sid" -w '\nHTTP:%{http_code}' "$api$2"
  fi
  printf '\n@@PICC@@\n'
  shift 3
done
if [ -n "$sid" ]; then curl -s -m 5 -X DELETE -H "X-FTL-SID: $sid" "$api/auth" >/dev/null; fi
'''


@dataclass
class PiholeConfig:
    exec_prefix: str = "docker exec pihole"     # how to get a shell where Pi-hole runs
    api: str = "http://127.0.0.1:8053/api"       # Pi-hole's API, as seen from that shell

    @classmethod
    def load(cls) -> "PiholeConfig":
        """Defaults fit this repo's docker-compose.yml. Override in picc/pihole.env or the environment."""
        vals: dict[str, str] = {}
        for f in (Path(__file__).with_name("pihole.env"), Path.home() / ".config" / "picc" / "pihole.env"):
            if f.is_file():
                for line in f.read_text().splitlines():
                    k, _, v = line.partition("=")
                    if k.strip() and not k.strip().startswith("#") and v.strip():
                        vals.setdefault(k.strip(), v.strip().strip('"').strip("'"))
        get = lambda k, d: os.environ.get(k) or vals.get(k) or d
        return cls(exec_prefix=get("PICC_PIHOLE_EXEC", cls.exec_prefix), api=get("PICC_PIHOLE_API", cls.api))


# ── what the tab shows ──────────────────────────────────────────────────────

LIST_STATUS = {0: ("not downloaded yet", IDLE), 1: ("downloaded", OK), 2: ("up to date", OK),
               3: ("download failed, using the cached copy", WARN), 4: ("download failed, no copy", BAD)}


@dataclass
class AdList:
    address: str
    enabled: bool = True
    comment: str = ""
    number: int = 0            # domains on it
    status: int = 0
    updated: float = 0.0       # unix time of the last successful download
    groups: list[int] = field(default_factory=lambda: [0])
    invalid: int = 0

    @property
    def key(self) -> str:
        return "list:" + self.address

    @property
    def state(self) -> str:
        return "off" if not self.enabled else LIST_STATUS.get(self.status, ("?", IDLE))[0]

    @property
    def level(self) -> str:
        return IDLE if not self.enabled else LIST_STATUS.get(self.status, ("?", IDLE))[1]


@dataclass
class DomainEntry:
    domain: str
    type: str                  # "allow" / "deny"
    kind: str = "exact"        # "exact" / "regex"
    enabled: bool = True
    comment: str = ""
    groups: list[int] = field(default_factory=lambda: [0])

    @property
    def key(self) -> str:
        return f"dom:{self.type}:{self.kind}:{self.domain}"

    @property
    def allowed(self) -> bool:
        return self.type == "allow"

    @property
    def level(self) -> str:
        return IDLE if not self.enabled else (OK if self.allowed else WARN)


@dataclass
class TopDomain:
    domain: str
    count: int

    @property
    def key(self) -> str:
        return "top:" + self.domain


@dataclass
class PiholeState:
    taken_at: float = 0.0
    blocking: str = "?"        # enabled / disabled / failed / unknown
    blocking_timer: float | None = None   # seconds until blocking comes back on
    total: int = 0
    blocked: int = 0
    percent: float = 0.0
    gravity_domains: int = 0
    gravity_updated: float = 0.0
    lists: list[AdList] = field(default_factory=list)
    domains: list[DomainEntry] = field(default_factory=list)
    top: list[TopDomain] = field(default_factory=list)
    error: str = ""

    @property
    def allowed(self) -> set[str]:
        """Exact allow entries that are switched on (a switched-off one doesn't override blocking)."""
        return {d.domain.lower() for d in self.domains if d.allowed and d.kind == "exact" and d.enabled}


# ── parsing ─────────────────────────────────────────────────────────────────

def split_output(out: str) -> tuple[dict, list[tuple[int, dict | str]]]:
    """The script's output -> (auth reply, [(http status, json or text), ...])."""
    parts = out.split(f"\n{SEP}\n")
    try:
        auth = json.loads(parts[0] or "{}")
    except ValueError:
        auth = {"raw": parts[0][:300]}
    replies = []
    for p in parts[1:]:
        if not p.strip():
            continue
        body, _, code = p.rpartition("\nHTTP:")
        status = int(code) if code.strip().isdigit() else 0
        try:
            replies.append((status, json.loads(body) if body.strip() else {}))
        except ValueError:
            replies.append((status, body.strip()))
    return auth, replies


def auth_problem(auth: dict) -> str:
    sess = auth.get("session") if isinstance(auth, dict) else None
    if isinstance(sess, dict) and sess.get("valid"):
        return ""
    if "raw" in auth:
        return "Pi-hole's API didn't answer. picc needs Pi-hole v6, with its web server on port 8053."
    return ("Pi-hole refused picc's login with its CLI password. Is the container running Pi-hole v6? "
            "Check with: docker exec pihole pihole -v")


def api_error(status: int, reply) -> str:
    if isinstance(reply, dict) and isinstance(reply.get("error"), dict):
        e = reply["error"]
        return " ".join(x for x in (e.get("message", ""), e.get("hint") or "") if x).strip() or e.get("key", "")
    if status == 404:
        return "not found (is this Pi-hole v6?)"
    if status == 0:
        return "no answer from Pi-hole"
    return f"HTTP {status}"


def parse_state(replies: list[tuple[int, object]]) -> PiholeState:
    """Replies to READ_CALLS, in order."""
    st = PiholeState(taken_at=time.time())
    get = lambda i: replies[i][1] if i < len(replies) and isinstance(replies[i][1], dict) else {}
    summary, blocking, lists, domains, top = (get(i) for i in range(5))
    q = summary.get("queries", {})
    st.total, st.blocked = int(q.get("total", 0) or 0), int(q.get("blocked", 0) or 0)
    st.percent = float(q.get("percent_blocked", 0) or 0)
    g = summary.get("gravity", {})
    st.gravity_domains = int(g.get("domains_being_blocked", 0) or 0)
    st.gravity_updated = float(g.get("last_update", 0) or 0)
    st.blocking = str(blocking.get("blocking", "?"))
    st.blocking_timer = blocking.get("timer")
    for l in lists.get("lists", []):
        if l.get("type", "block") != "block":
            continue
        st.lists.append(AdList(address=l.get("address", ""), enabled=bool(l.get("enabled", True)),
                               comment=l.get("comment") or "", number=int(l.get("number", 0) or 0),
                               status=int(l.get("status", 0) or 0), updated=float(l.get("date_updated", 0) or 0),
                               groups=list(l.get("groups") or [0]), invalid=int(l.get("invalid_domains", 0) or 0)))
    for d in domains.get("domains", []):
        st.domains.append(DomainEntry(domain=d.get("domain", ""), type=d.get("type", ""),
                                      kind=d.get("kind", "exact"), enabled=bool(d.get("enabled", True)),
                                      comment=d.get("comment") or "", groups=list(d.get("groups") or [0])))
    for d in top.get("domains", []):
        st.top.append(TopDomain(d.get("domain", ""), int(d.get("count", 0) or 0)))
    st.lists.sort(key=lambda l: (l.level != BAD, not l.enabled, l.address))
    st.domains.sort(key=lambda d: (d.type, d.domain))
    return st


READ_CALLS = [
    api_call("GET", "/stats/summary"),
    api_call("GET", "/dns/blocking"),
    api_call("GET", "/lists?type=block"),
    api_call("GET", "/domains"),
    api_call("GET", "/stats/top_domains?blocked=true&count=25"),
]


def explain_search(domain: str, reply: dict) -> str:
    """GET /search/<domain> -> plain English."""
    s = reply.get("search", {}) if isinstance(reply, dict) else {}
    lines = []
    mine = s.get("domains", []) or []
    allow = [d for d in mine if d.get("type") == "allow" and d.get("enabled", True)]
    deny = [d for d in mine if d.get("type") == "deny" and d.get("enabled", True)]
    lists = [g for g in s.get("gravity", []) or [] if g.get("type", "block") == "block" and g.get("enabled", True)]
    if allow:
        lines.append(f"✔ {domain} is ALLOWED: it matches your allowlist "
                     + ", ".join(f"{d.get('domain')} ({d.get('kind', 'exact')})" for d in allow) + ".")
        if deny or lists:
            lines.append("  The allowlist wins over everything below.")
    if deny:
        lines.append(f"✖ Blocked by your own entry: " + ", ".join(
            f"{d.get('domain')} ({d.get('kind', 'exact')})" for d in deny))
    if lists:
        addrs = list(dict.fromkeys(g.get("address", "?") for g in lists))
        lines.append(f"✖ On {len(addrs)} blocklist{'s' if len(addrs) != 1 else ''}:")
        lines += [f"   {a}" for a in addrs[:10]]
    if not lines:
        lines.append(f"✔ {domain} isn't blocked by Pi-hole: it's on no blocklist and none of your entries match.")
    if allow or not (deny or lists):
        return "\n".join(lines)
    return "\n".join(lines + ["", "picc doesn't change the allowlist. To unblock it, add it in Pi-hole's admin page "
                                  "(Domains → Allow), or switch off the blocklist it's on."])


def looks_like_list(url: str, allowed: set[str]) -> str:
    """'' if fine, else why this address probably isn't a blocklist."""
    u = urllib.parse.urlparse(url.strip())
    if u.scheme not in ("http", "https", "file") or (u.scheme != "file" and not u.netloc):
        return "That isn't a web address (it should start with https://)."
    host = (u.hostname or "").lower()
    if host in allowed:
        return f"{host} is on your allowlist: it's a site you use, not a blocklist."
    if u.scheme != "file" and u.path in ("", "/"):
        return "That's a website, not a list file. Blocklists are files, e.g. https://…/hosts or …/list.txt."
    return ""


DOMAIN_RE = re.compile(r"^(?=.{1,253}$)([a-z0-9_]([a-z0-9_-]{0,61}[a-z0-9_])?\.)+[a-z0-9-]{2,63}$")


def clean_domain(text: str) -> str:
    """'https://Ads.Example.com/x' -> 'ads.example.com'. '' if it isn't a domain."""
    t = text.strip().lower()
    if "://" in t:
        t = urllib.parse.urlparse(t).hostname or ""
    t = t.split("/")[0].strip(".")
    return t if DOMAIN_RE.match(t) else ""


def q(s: str) -> str:
    return urllib.parse.quote(s, safe="")


# ── the live source ─────────────────────────────────────────────────────────

class PiholeSource:
    def __init__(self, runner, config: PiholeConfig | None = None):
        self.runner = runner
        self.cfg = config or PiholeConfig.load()

    def _command(self, calls: list[tuple[str, str, str]]) -> str:
        args = " ".join(shlex.quote(x) for c in calls for x in c)
        return f"{self.cfg.exec_prefix} sh -c {shlex.quote(SCRIPT)} picc {shlex.quote(self.cfg.api)} {args}"

    def call(self, calls: list[tuple[str, str, str]], timeout: float = 30):
        """-> (problem or '', [(status, reply), ...])."""
        r = self.runner.run(self._command(calls), timeout=timeout)
        if r.rc != 0:
            err = (r.err or r.out).strip().splitlines()
            low = (r.err or "").lower()
            if "no such container" in low or "is not running" in low:
                return "The Pi-hole container isn't running. Start it in the Containers tab.", []
            if "permission denied" in low and "docker" in low:
                return "Your user can't use Docker (add it to the docker group).", []
            if "executable file not found" in low or "not found" in low and "curl" in low:
                return "curl is missing inside the Pi-hole container.", []
            return f"Couldn't reach Pi-hole: {err[-1] if err else f'exit code {r.rc}'}", []
        auth, replies = split_output(r.out)
        problem = auth_problem(auth)
        return problem, replies

    def snapshot(self) -> PiholeState:
        problem, replies = self.call(READ_CALLS)
        if problem:
            return PiholeState(taken_at=time.time(), error=problem)
        st = parse_state(replies)
        names = ["stats", "blocking state", "blocklists", "domains", "top blocked"]
        failed = [(names[i], s, r) for i, (s, r) in enumerate(replies[:len(names)]) if not s or s >= 400]
        if len(replies) < len(READ_CALLS):
            failed.append(("some replies", 0, {}))
        if failed:
            # don't show zeros or empty lists as if they were real
            st.error = ("Pi-hole didn't answer for " + ", ".join(n for n, _, _ in failed) + ": "
                        + api_error(failed[0][1], failed[0][2]))
        return st

    def perform(self, calls: list[tuple[str, str, str]]):
        """Run confirmed write calls. -> Result. Written to picc's action log like every action."""
        from .source import Result, log_action
        recheck(calls)
        problem, replies = self.call(calls, timeout=60)
        r = Result(0, "")
        if problem:
            r = Result(1, "", problem)
        elif len(replies) < len(calls):
            r = Result(1, "", "Pi-hole didn't answer every call: refresh (r) to see what changed.")
        else:
            for status, reply in replies:
                if not status or status >= 400:
                    r = Result(1, "", api_error(status, reply))
                    break
        log_action(" ; ".join(f"pihole-api {m} {p}" for m, p, _ in calls), r)
        return r

    def check(self, domain: str) -> str:
        problem, replies = self.call([api_call("GET", f"/search/{q(domain)}?partial=false&N=20")])
        if problem:
            return problem
        if not replies:
            return "Pi-hole didn't answer."
        status, reply = replies[0]
        if status >= 400 or not isinstance(reply, dict):
            return "Pi-hole couldn't check it: " + api_error(status, reply)
        return explain_search(domain, reply)

    def gravity_command(self) -> str:
        return f"{self.cfg.exec_prefix} pihole -g 2>&1"

    def follow(self, action):
        """Live output of a long command (gravity) for the log window."""
        from .source import Result, log_action
        log_action(action.command + "  (started, output shown live)", Result(0, ""))
        return self.runner.follow(action.command)


class DemoPihole:
    """Pi-hole for --demo and tests. Includes allowlist entries, which stay untouched."""

    def __init__(self):
        now = time.time()
        self.state = PiholeState(
            blocking="enabled", total=48210, blocked=6120, percent=12.7, gravity_domains=212_480,
            gravity_updated=now - 2 * 86400,
            lists=[
                AdList("https://raw.githubusercontent.com/StevenBlack/hosts/master/hosts", True, "Default", 81_400, 2, now - 2 * 86400),
                AdList("https://big.oisd.nl", True, "OISD big", 131_000, 2, now - 2 * 86400),
                AdList("https://example.org/dead-list.txt", True, "old list", 0, 4, 0),
                AdList("https://v.firebog.net/hosts/Easyprivacy.txt", False, "privacy (off)", 0, 0, 0),
            ],
            domains=[
                DomainEntry("region1.v2.argotunnel.com", "allow", comment="Cloudflare tunnel"),
                DomainEntry("region2.v2.argotunnel.com", "allow", comment="Cloudflare tunnel"),
                DomainEntry("ads.example.net", "deny", comment="added by picc"),
                DomainEntry(r"(^|\.)doubleclick\.net$", "deny", "regex", comment="ads"),
            ],
            top=[TopDomain("telemetry.example.com", 1830), TopDomain("ads.example.net", 922),
                 TopDomain("tracker.example.org", 640), TopDomain("metrics.example.io", 377)],
        )
        self.calls: list[tuple[str, str, str]] = []     # for tests: every write requested

    def snapshot(self) -> PiholeState:
        import copy
        st = copy.deepcopy(self.state)
        st.taken_at = time.time()
        return st

    def perform(self, calls):
        from .source import Result
        recheck(calls)
        for method, path, body in calls:
            self.calls.append((method, path, body))
            data = json.loads(body) if body else {}
            st = self.state
            if path.startswith("/domains/deny/"):
                kind = path.split("/")[3]
                if method == "POST":
                    st.domains.append(DomainEntry(data["domain"], "deny", kind, True, data.get("comment", "")))
                else:
                    name = urllib.parse.unquote(path.split("/", 4)[4])
                    for d in list(st.domains):
                        if d.type == "deny" and d.domain == name:
                            if method == "DELETE":
                                st.domains.remove(d)
                            else:
                                d.enabled = bool(data.get("enabled", d.enabled))
            elif path.startswith("/lists"):
                if method == "POST":
                    st.lists.append(AdList(data["address"], True, data.get("comment", "")))
                else:
                    addr = urllib.parse.unquote(path.split("?")[0].split("/", 2)[2])
                    for l in list(st.lists):
                        if l.address == addr:
                            if method == "DELETE":
                                st.lists.remove(l)
                            else:
                                l.enabled = bool(data.get("enabled", l.enabled))
            elif path == "/dns/blocking":
                st.blocking = "enabled" if data.get("blocking") else "disabled"
                st.blocking_timer = data.get("timer")
        return Result(0, "")

    def check(self, domain: str) -> str:
        mine = [{"domain": d.domain, "type": d.type, "kind": d.kind, "enabled": d.enabled}
                for d in self.state.domains if d.kind == "exact" and d.domain == domain]
        grav = [{"address": "https://big.oisd.nl", "type": "block", "enabled": True}] if "ads" in domain or "telemetry" in domain else []
        return explain_search(domain, {"search": {"domains": mine, "gravity": grav}})

    def gravity_command(self) -> str:
        return "pihole -g (demo)"

    def follow(self, action):
        from .demo import _FakeFollow
        self.calls.append(("GRAVITY", action.command, ""))
        self.state.gravity_updated = time.time()
        return _FakeFollow("gravity")
