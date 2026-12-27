"""Which asks to Hermes are quick, so qwen3 can skip its thinking step on them.

qwen3 thinks before every answer (<think>...</think>), and on the PC's 8 GB GPU that thinking is most
of a reply's time and output tokens. A status check ("is jellyfin up?", "what's downloading?") needs
no reasoning: the prompt already names the tool to call. For those the bot ends the owner's message with
qwen3's soft switch "/no_think", and the model answers straight away (an empty <think></think>).
Every other ask of the owner's ends with "/think": qwen3 follows the newest switch in a conversation, and
an earlier "/no_think" stays in it, so troubleshooting ("sonarr keeps crashing", "why is it slow?")
after a quick ask still gets the full reasoning.

qwen3.5 (Hermes since 2026-12-19) has no soft switch: hermes/think-switch, the proxy in front of
Ollama for Hermes, removes the mark and sends a "/no_think" ask with Ollama's "think": false.

Pure and standard library only: the bot (hermes.py) and hermes/evals/run_evals.py both use it.
"""
from __future__ import annotations

import re

SWITCH = "/no_think"
THINK = "/think"
MAX_WORDS = 12          # longer asks carry detail worth reasoning about

# Words that mean "find the cause", "change something" or "give an opinion": these keep thinking on,
# even when the rest of the ask looks like a status check.
_HARD = re.compile(
    r"\b(why|how come|crash\w*|stuck|slow\w*|freez\w*|hang\w*|lag\w*|error\w*|fail\w*|broke\w*|"
    r"fix\w*|repair\w*|restart\w*|reboot\w*|delete\w*|remove\w*|restore\w*|kill\w*|stop\w*|"
    r"leak\w*|wrong|problems?|issue with|not working|doesn'?t|won'?t|can'?t|cannot|keeps?|again|"
    r"investigate|debug\w*|diagnos\w*|troubleshoot\w*|should|better|best|recommend\w*|vs|versus|"
    r"pick|compare|explain|install\w*|update it|upgrade\w*|config\w*|set ?up|change|"
    r"is it|safe\w*|idea|worth|good|bad|risk\w*|(ok|okay|fine) to|can i|turn|leave|keep)\b"
    r"|warum|hängt|langsam|kaputt|fehler|reparier|neustart",
    re.I)

# The quick routes, matched against the whole ask (lowercase, end punctuation dropped). Most mirror
# the "These are TASKS, not chat" list and the playbook index in hermes/manifests/04-agenttemplate.yaml.
_QUICK = [re.compile(p, re.I) for p in (
    r"/?help",
    r"what can you do",
    r"(which|what) tools( do you have)?",
    r"list (all )?(your )?tools",
    r"who (are you|am i)",
    r"do you know who i am",
    r"what (needs|requires) my approval|what can you do without asking",
    # "is jellyfin up?", "are the arr apps running?", "is the vpn on?"
    r"(is|are) (the |my )?[\w.:/+-]{1,30}( [\w.:/+-]{1,30}){0,2} (up|ok|okay|on|running|alive|online|healthy|fine|working|"
    r"down|off|reachable|connected)( (right )?now)?",
    r"(how is|how's|hows) (the |my )?pi( doing)?( (right )?now)?",
    r"(is )?(the |my )?pi (ok|okay|fine|healthy|up)",
    r"(pi |hermes )?status",
    r"check everything",
    r"anything wrong( with the pi)?",
    r"(what'?s|what is|whats) (downloading|running|up)( (right )?now| at the moment)?",
    r"(list|show)( me)?( the| my| all)? (containers|services|downloads|hosts|servers|torrents)",
    r"(any|list|show)( me)?( the| my)? open (issues|prs|pull requests)( on github)?",
    r"do i have [\w .:'&!,-]{1,60}",
    r"did my (last |latest )?(merge|pr|commit) deploy( to the pi)?",
    r"is (any|a) (disk|drive) (getting |almost )?full",
    r"(how much )?(disk|free) space( is)?( left)?( on the pi)?",
    r"what do you remember about [\w .:'-]{1,40}",
    r"wie geht es( dem pi)?",
    r"wie geht's",
    r"hilfe",
    r"wer bist du",
)]


def _clean(text: str) -> str:
    return " ".join((text or "").split()).strip(" ?!.,").strip()


def is_quick(text: str | None) -> bool:
    """True for a short status check or lookup whose route the prompt already names."""
    t = _clean(text or "")
    if not t or len(t.split()) > MAX_WORDS or "\n" in (text or "").strip():
        return False
    if t.upper().startswith(("AUTOMATIC ALERT", "AUTOMATIC EVENT")) or _HARD.search(t):
        return False
    return any(p.fullmatch(t) for p in _QUICK)


def mark(text: str, quick: bool = True) -> str:
    """The ask as sent to the model: qwen3's switch on a line of its own at the end, "/no_think" for a
    quick ask, "/think" for any other."""
    return f"{unmark(text).rstrip()}\n{SWITCH if quick else THINK}"


def switch_of(text: str | None) -> bool | None:
    """True for an ask marked "/no_think", False for "/think", None for one with no switch."""
    t = (text or "").rstrip()
    return True if t.endswith(SWITCH) else False if t.endswith(THINK) else None


def unmark(text: str) -> str:
    """The ask as the owner wrote it (for titles, job cards and resending), without the switch."""
    t = (text or "").rstrip()
    for sw in (SWITCH, THINK):
        if t.endswith(sw):
            return t[: -len(sw)].rstrip()
    return text or ""
