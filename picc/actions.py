"""What you can do to each row, and how careful picc is about it.

Every action is one shell command, shown to you before it runs. Three levels of care:
  normal     a Yes/No question, "No" focused
  critical   the same, plus what breaks while it's down (Pi-hole = DNS for the house, …)
  dangerous  you type the name to confirm: stopping it can cut you off from the Pi
"""
from __future__ import annotations

import json
import shlex
from dataclasses import dataclass

from .model import Container, Job, Listener, Service
from .pihole import AdList, DomainEntry, TopDomain, api_call, q as urlq
from .storage import BigItem, can_delete, human

NORMAL, CRITICAL, DANGEROUS = "normal", "critical", "dangerous"


@dataclass
class Action:
    id: str               # start / stop / restart / logs / run / pause / resume / reset / goto
    label: str            # what the menu says
    target: str           # the name you'd recognise: "pihole", "gsbot"
    command: str = ""     # the shell command (empty for logs / goto, which picc handles itself)
    risk: str = NORMAL
    warning: str = ""     # what breaks while it's down, for critical / dangerous
    root: bool = False    # needs root: run through sudo
    hint: str = ""        # one line under the menu entry
    done: str = ""        # past tense for the result toast: "restarted"
    stdin: str | None = None      # some commands read their input (crontab -)
    edit_cron: tuple[str, str, bool] | None = None   # (crontab owner, exact line, pause?) done in Python
    api: list[tuple[str, str, str]] | None = None    # Pi-hole API calls instead of a shell command
    confirmation: str | None = None  # exact text required for dangerous actions; defaults to target

    @property
    def confirm(self) -> bool:
        return self.id not in ("logs", "goto", "check", "scanhere", "browse") and not self.id.startswith("br-")


# What stops working while each piece is down. Keys are container / service names.
IMPACT = {
    "pihole": "Pi-hole answers DNS for the whole house. While it's down, websites stop loading on "
              "every device that uses it (a restart takes a few seconds).",
    "pihole-FTL": "Pi-hole answers DNS for the whole house. While it's down, websites stop loading.",
    "gluetun": "qBittorrent, Jackett and FlareSolverr use Gluetun's network. They lose their "
               "connection, and need a restart after Gluetun is back.",
    "cloudflared": "Jellyfin from outside the house stops working until it's back.",
    "gsbot": "The Telegram bot goes offline: no alerts and no commands until it's back.",
    "docker": "Every container stops with it: Pi-hole (DNS for the house), Plex, Jellyfin, downloads.",
    "containerd": "Every container stops with it: Pi-hole (DNS for the house), Plex, Jellyfin, downloads.",
    "ssh": "SSH is how you reach this Pi. Stopping it can lock you out; a restart is usually safe.",
    "sshd": "SSH is how you reach this Pi. Stopping it can lock you out; a restart is usually safe.",
    "NetworkManager": "The Pi can drop off the network, and you with it.",
    "dhcpcd": "The Pi can drop off the network, and you with it.",
    "systemd-networkd": "The Pi can drop off the network, and you with it.",
    "pi-github-webhook": "Merges to main stop reaching the Pi while it's stopped.",
}
# Stopping these can cut the connection you're using to run picc, or everything at once.
DANGEROUS_STOP = {"docker", "containerd", "ssh", "sshd", "NetworkManager", "dhcpcd", "systemd-networkd"}


def _q(s: str) -> str:
    return shlex.quote(s)


def _risk(name: str, stopping: bool) -> tuple[str, str]:
    if name not in IMPACT:
        return NORMAL, ""
    if stopping and name in DANGEROUS_STOP:
        return DANGEROUS, IMPACT[name]
    return CRITICAL, IMPACT[name]


def container_actions(c: Container) -> list[Action]:
    n = c.name
    out = []
    if c.state in ("running", "restarting", "paused"):
        risk, warn = _risk(n, stopping=False)
        out.append(Action("restart", "Restart", n, f"docker restart {_q(n)}", risk, warn,
                          hint="stop it and start it again", done="restarted"))
        risk, warn = _risk(n, stopping=True)
        out.append(Action("stop", "Stop", n, f"docker stop {_q(n)}", risk, warn,
                          hint="it stays stopped until you start it again, even after a reboot",
                          done="stopped"))
    else:
        out.append(Action("start", "Start", n, f"docker start {_q(n)}", hint="start it again", done="started"))
    out.append(Action("logs", "Live logs", n, f"docker logs -f --tail 200 {_q(n)} 2>&1",
                      hint="follow its output as it happens (Esc to close)"))
    return out


def service_actions(s: Service) -> list[Action]:
    n, u = s.name, s.unit
    out = []
    if s.active in ("active", "activating", "reloading"):
        risk, warn = _risk(n, stopping=False)
        out.append(Action("restart", "Restart", n, f"systemctl restart {_q(u)}", risk, warn, root=True,
                          hint="stop it and start it again", done="restarted"))
        risk, warn = _risk(n, stopping=True)
        out.append(Action("stop", "Stop", n, f"systemctl stop {_q(u)}", risk, warn, root=True,
                          hint="it stays stopped until you start it (if it's enabled, a reboot starts it)",
                          done="stopped"))
    else:
        risk, warn = _risk(n, stopping=False)
        out.append(Action("start", "Start", n, f"systemctl start {_q(u)}", NORMAL, "", root=True,
                          hint="start it now", done="started"))
    if s.active == "failed":
        out.append(Action("reset", "Clear the failed state", n, f"systemctl reset-failed {_q(u)}", root=True,
                          hint="stops showing it in red, without starting it", done="cleared"))
    out.append(Action("logs", "Live logs", n, f"journalctl -u {_q(u)} -f -n 200 --no-pager 2>&1",
                      hint="its journal, following new lines (Esc to close)"))
    return out


def job_actions(j: Job, me: str = "") -> list[Action]:
    out = []
    if j.kind == "timer":
        svc = j.command
        warn = IMPACT.get(j.name, "")
        out.append(Action("run", "Run now", j.name, f"systemctl start {_q(svc)}", root=True,
                          hint=f"start {svc} once, without waiting for the timer", done="started"))
        if j.paused:
            out.append(Action("resume", "Resume the schedule", j.name, f"systemctl enable --now {_q(j.name + '.timer')}",
                              root=True, hint="turn the timer back on, also after reboots", done="resumed"))
        else:
            out.append(Action("pause", "Pause the schedule", j.name, f"systemctl disable --now {_q(j.name + '.timer')}",
                              CRITICAL if warn else NORMAL, warn, root=True,
                              hint="no more runs until you resume it, also after reboots", done="paused"))
        out.append(Action("logs", "Live logs", j.name, f"journalctl -u {_q(svc)} -f -n 200 --no-pager 2>&1",
                          hint="what its runs printed, following new lines (Esc to close)"))
        return out

    # cron: run the command as its user, in the background (it may take a while)
    inner = f"nohup sh -c {_q(j.command)} </dev/null >/dev/null 2>&1 &"
    runner_user = j.user or me
    if runner_user in (me, "") or (runner_user == "root" and me == "root"):
        cmd, root = f"sh -c {_q(inner)}", False
    elif runner_user == "root":
        cmd, root = f"sh -c {_q(inner)}", True
    else:
        cmd, root = f"sudo -n -u {_q(runner_user)} sh -c {_q(inner)}", False
    out.append(Action("run", "Run now", j.name, cmd, root=root,
                      hint=f"start it once in the background, as {runner_user or 'you'}", done="started"))
    if j.editable:
        owner = j.source.removeprefix("crontab of ")
        if j.paused:
            out.append(Action("resume", "Resume", j.name, f"un-comment this line in {owner}'s crontab: {j.line}",
                              root=owner != me, hint="put the line back in the crontab", done="resumed",
                              edit_cron=(owner, j.line, False)))
        else:
            out.append(Action("pause", "Pause", j.name, f"comment out this line in {owner}'s crontab: {j.line}",
                              root=owner != me, hint="comment the line out (picc can put it back)", done="paused",
                              edit_cron=(owner, j.line, True)))
    return out


def listener_actions(l: Listener) -> list[Action]:
    if not l.owner:
        return []
    return [Action("goto", f"Go to {l.owner}", l.owner, hint="show who owns this port")]


# ── Pi-hole ──

def _api_text(calls) -> str:
    out = []
    for m, path, body in calls:
        b = json.loads(body) if body else {}
        b.pop("groups", None)
        out.append(f"Pi-hole API: {m} {path}" + (f" {json.dumps(b)}" if b else ""))
    return "\n".join(out)


def _api_action(id_, label, target, calls, **kw) -> Action:
    return Action(id_, label, target, _api_text(calls), api=calls, **kw)


def adlist_actions(l: AdList) -> list[Action]:
    path = f"/lists/{urlq(l.address)}?type=block"
    body = {"comment": l.comment, "groups": l.groups, "enabled": not l.enabled, "type": "block"}
    after = ": press g to update gravity so it takes effect"
    return [
        _api_action("toggle", "Switch off" if l.enabled else "Switch on", l.address, [api_call("PUT", path, body)],
                    hint="takes effect at the next gravity update (g)",
                    done=("switched off" if l.enabled else "switched on") + after),
        _api_action("remove", "Remove", l.address, [api_call("DELETE", path)],
                    hint="its domains stay blocked until the next gravity update (g)", done="removed" + after),
    ]


def domain_actions(d: DomainEntry) -> list[Action]:
    if d.allowed:
        return []                     # the allowlist is read-only in picc
    path = f"/domains/deny/{d.kind}/{urlq(d.domain)}"
    body = {"comment": d.comment, "groups": d.groups, "enabled": not d.enabled, "type": "deny", "kind": d.kind}
    return [
        _api_action("unblock", "Remove this block", d.domain, [api_call("DELETE", path)],
                    hint="takes it off your denylist (blocklists may still block it)", done="unblocked"),
        _api_action("toggle", "Switch off" if d.enabled else "Switch on", d.domain, [api_call("PUT", path, body)],
                    hint="keep the entry but stop using it" if d.enabled else "use the entry again",
                    done="switched off" if d.enabled else "switched on"),
    ]


def top_actions(t: TopDomain) -> list[Action]:
    return [Action("check", "Why is it blocked?", t.domain, hint="which blocklist or entry blocks it")]


def block_domain_action(domain: str) -> Action:
    return _api_action("block", "Block", domain, [api_call(
        "POST", "/domains/deny/exact", {"domain": domain, "comment": "added by picc", "enabled": True})],
        hint="every device using Pi-hole stops reaching it", done="blocked")


def add_list_action(url: str) -> Action:
    return _api_action("addlist", "Add the blocklist", url, [api_call(
        "POST", "/lists?type=block", {"address": url, "comment": "added by picc", "enabled": True, "type": "block"})],
        hint="its domains get blocked after the next gravity update (g)",
        done="added: press g to update gravity so it takes effect")


def gravity_action(command: str) -> Action:
    return Action("gravity", "Update gravity", "Pi-hole's blocklists", command,
                  hint="download every list again and rebuild what's blocked (takes a minute)", done="updated")


def blocking_action(enabled_now: bool) -> Action:
    if enabled_now:
        return _api_action("pause", "Pause ad blocking for 5 minutes", "ad blocking", [api_call(
            "POST", "/dns/blocking", {"blocking": False, "timer": 300})], risk=CRITICAL,
            warning="Ads and trackers get through on every device until it comes back on by itself in 5 minutes.",
            hint="handy to test if Pi-hole is what breaks a site", done="paused for 5 minutes")
    return _api_action("resume", "Turn ad blocking back on", "ad blocking", [api_call(
        "POST", "/dns/blocking", {"blocking": True, "timer": None})], hint="blocking starts again now", done="on again")


# ── Storage ──

def bigitem_actions(b: BigItem) -> list[Action]:
    folder = b.path if b.is_dir else b.path.rsplit("/", 1)[0] or "/"
    out = [Action("browse", "Open in the browser", folder, hint="look around, select several, delete")]
    out += [Action("scanhere", "Biggest folders inside" if b.is_dir else "Biggest folders next to it",
                  b.path if b.is_dir else b.path.rsplit("/", 1)[0] or "/", hint="scan just this folder")]
    if b.deletable:
        name = b.path.rsplit("/", 1)[-1]
        out.append(Action("delete", "Delete this file", name, f"rm -- {shlex.quote(b.path)}", DANGEROUS,
                          f"File to delete: {b.path}\n\n"
                          f"This deletes {human(b.size)} for good: there's no bin to get it back from. "
                          "If qBittorrent still seeds it, that torrent shows an error; if it's in Plex or "
                          "Jellyfin, it leaves the library at the next scan.",
                          hint="can't be undone; type confirm to continue", done="deleted",
                          confirmation="confirm"))
    return out


def delete_many_action(items: list[BigItem], mounts=()) -> Action | str:
    """One action that deletes every selected file and folder, or why picc won't."""
    if not items:
        return "Nothing is selected: press Space on rows to select them."
    blocked = [(i.path, can_delete(i.path, mounts)) for i in items if can_delete(i.path, mounts)]
    if blocked:
        p, why = blocked[0]
        more = f" (and {len(blocked) - 1} more)" if len(blocked) > 1 else ""
        return f"picc won't delete {p}{more}: {why}. Unselect it first."
    n = len(items)
    total = sum(i.size for i in items)
    paths = "\n".join(f"  {item.path}{'/' if item.is_dir else ''}" for item in items)
    folders = sum(i.is_dir for i in items)
    target = items[0].name if n == 1 else f"{n} items"
    return Action("deletemany", "Delete", target, "rm -r -- " + " ".join(shlex.quote(i.path) for i in items),
                  DANGEROUS, f"Files and folders to delete:\n{paths}\n\n"
                  f"This deletes {human(total)}"
                  + (", including everything inside the listed folders" if folders else "")
                  + " for good: there's no bin. If qBittorrent still seeds any of it, those torrents show errors; "
                  "Plex and Jellyfin drop it at their next scan.",
                  hint="can't be undone; type confirm to continue", done="deleted", confirmation="confirm")


def cleanup_actions(sizes: dict[str, int]) -> list[Action]:
    def about(k):
        return f"frees about {human(sizes[k])}" if sizes.get(k) else "frees what it can"
    return [
        Action("prune", "Remove Docker images no container uses", "unused Docker images",
               "docker image prune -af", hint=about("docker") + "; images in use are kept", done="removed"),
        Action("vacuum", "Shrink the system log to 200 MB", "the system log",
               "journalctl --vacuum-size=200M", root=True, hint=about("journal") + "; keeps the newest logs",
               done="shrunk"),
        Action("aptclean", "Clear apt's download cache", "apt's download cache", "apt-get clean", root=True,
               hint=about("apt") + "; only installer files already used", done="cleared"),
    ]


def actions_for(kind: str, obj, me: str = "", read_only: bool = False) -> list[Action]:
    acts = {"container": container_actions, "service": service_actions, "listener": listener_actions,
            "adlist": adlist_actions, "domain": domain_actions, "topblocked": top_actions,
            "bigfile": bigitem_actions, "bigdir": bigitem_actions}
    if kind == "job":
        out = job_actions(obj, me)
    elif kind in acts:
        out = acts[kind](obj)
    else:
        out = []
    if read_only:
        out = [a for a in out if not a.confirm]
    return out


def question(a: Action) -> str:
    verbs = {"restart": "Restart", "stop": "Stop", "start": "Start", "run": "Run", "pause": "Pause",
             "resume": "Resume", "reset": "Clear the failed state of", "block": "Block",
             "unblock": "Remove the block on", "remove": "Remove", "addlist": "Add the blocklist",
             "gravity": "Update", "toggle": a.label, "delete": "Delete",
             "prune": "Remove", "vacuum": "Shrink", "aptclean": "Clear", "deletemany": "Delete"}
    return f"{verbs.get(a.id, a.label)} {a.target}?"
