"""log_search: find a word or phrase in the Pi's logs (systemd journal + Docker container logs). Read-only.

Runs ON the Pi (sent by hermes-ssh's log_search tool) as the SSH user, no sudo, standard library only.
Usage: python3 log_search.py <text> <where> <hours>
  where: all (journal + every container), system (whole journal), kernel, bot (gsbot),
         a systemd unit (e.g. ssh, fail2ban.service) or a container name (e.g. sonarr)
The text is matched literally (not a regex), case-insensitive.
"""
import subprocess
import sys

text, where, hours = sys.argv[1], sys.argv[2], int(sys.argv[3])
needle = text.lower()
MAX_PER_SOURCE, MAX_TOTAL = 15, 40


def lines_of(cmd, timeout=40):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, errors="replace")
        return (p.stdout + p.stderr).splitlines()
    except subprocess.TimeoutExpired:
        return ["(this source took too long to read; try fewer hours)"]
    except OSError as e:
        return [f"(cannot read: {e})"]


def journal(*extra):
    return lines_of(["journalctl", "--no-pager", "-o", "short-iso", "--since", f"-{hours}h", *extra])


def containers():
    out = lines_of(["docker", "ps", "-a", "--format", "{{.Names}}"], 15)
    return sorted(n for n in out if n and not n.startswith("("))


sources = []
if where == "all":
    sources.append(("journal", lambda: journal()))
    sources += [(f"container {c}", lambda c=c: lines_of(["docker", "logs", "--timestamps", "--since", f"{hours}h", c]))
                for c in containers()]
elif where == "system":
    sources.append(("journal", lambda: journal()))
elif where == "kernel":
    sources.append(("kernel", lambda: journal("-k")))
elif where in ("bot", "gsbot"):
    sources.append(("gsbot", lambda: journal("-u", "gsbot")))
elif where in containers():
    sources.append((f"container {where}",
                    lambda: lines_of(["docker", "logs", "--timestamps", "--since", f"{hours}h", where])))
else:
    sources.append((f"unit {where}", lambda: journal("-u", where)))

total, shown, report = 0, 0, []
for name, read in sources:
    hits = [l for l in read() if needle in l.lower()]
    if not hits:
        continue
    total += len(hits)
    report.append(f"== {name}: {len(hits)} matching lines" + (f" (last {MAX_PER_SOURCE})" if len(hits) > MAX_PER_SOURCE else ""))
    for l in hits[-MAX_PER_SOURCE:]:
        if shown >= MAX_TOTAL:
            break
        report.append("  " + l[:220])
        shown += 1

print(f"searched for '{text}' in {where} over the last {hours} h: {total} matching lines")
if not total:
    print("no matches (the journal may not reach that far back; container logs are capped at 3 x 10 MB)")
print("\n".join(report))
if total > shown:
    print(f"({total - shown} more lines not shown; narrow it with where=<container> or fewer hours)")
