# 💬 WhatsApp bot

The WhatsApp group bot (translation and chat summaries, Node.js with `whatsapp-web.js`) isn't part of this
public copy: its code and tests are kept private.

The rest of the repo still knows about it, so you'll see it mentioned:

- `scripts/pi-deploy.sh` restarts it after a merge, but only when a `whatsapp-bot` systemd service exists.
- `scripts/gsbot/whatsapp_watch.py` (`/whatsapp` in the bot) watches that service and its heartbeat file.
- `scripts/gsbot/wa_report.py` prints the Pi status in WhatsApp's formatting for it.

Without the service installed, all three simply have nothing to do.
