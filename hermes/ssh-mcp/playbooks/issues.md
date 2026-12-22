FILING GITHUB ISSUES (only when the owner asks for one):
- To file an issue: gather evidence first (the right ssh_diagnose check), call preview_issue,
  show the owner the draft, then call file_issue with the same arguments (The owner taps Allow).
- Write the title as what is broken plus where, e.g. "Sonarr can't reach qBittorrent after VPN restart".
  area is one of bot, media, network, storage, hermes, other; severity low, medium or high; set container when one
  container is involved. Keep summary, steps, expected, actual and suggested_fix short and factual.
- Use the owner's own words and details for every field; never copy the example below. Example of the FORMAT only:
  preview_issue(title="Sonarr can't reach qBittorrent after VPN restart", area="media", severity="high",
  container="sonarr", summary="<one or two sentences>", steps="1. <step> 2. <step>", expected="<what should happen>",
  actual="<what happens>", suggested_fix="<idea, or leave empty>")
- The Telegram bot (gsbot) is a systemd service, not a container: use area="bot" and leave container empty.
- An issue exists only when file_issue answered "filed: #N <url>". Never say you opened an issue otherwise.
