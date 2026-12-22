# Handheld: game save backups to the Pi

Copies the Anbernic RG40XX H's RetroArch save files and save states to the Pi every time the
handheld joins Wi-Fi. It needs [muOS](https://muos.dev) on the handheld (the stock firmware can't run
it) and the Pi's handheld remote (`scripts/pc_remote.py`, [pc/README.md](../pc/README.md#handheld-remote-ansible-jobs-from-the-pi)).

- **On the handheld:** `save-backup.sh` reads muOS's save folders (`/run/muos/storage/save/file` and
  `/run/muos/storage/save/state`, the folders muOS's RetroArch config uses) and sends each new or
  changed file to the Pi. It never changes or deletes anything on the handheld.
- **On the Pi:** the saves land in `/mnt/Crucial_SSD/backups/handheld-saves/rg40xxh/`, in the same
  `file/<core>/` and `state/<core>/` layout. When a save changes, the older copy moves to
  `.versions/` with the time it was replaced; nothing is ever deleted.
- Each sync that sent something is posted to the bot's Telegram chat, e.g.
  `💾 Handheld saves (rg40xxh): 2 new, 1 updated`. A sync with nothing new posts nothing.

## Install (once muOS is on the card)

1. **On the Pi** (skip if you already ran it after this change):
   `sudo bash scripts/install-pc-remote.sh`. It makes the backup folder and prints the pc-remote token.
   If `/mnt/Crucial_SSD` isn't mounted it leaves save backups off; another folder:
   `sudo PC_REMOTE_SAVES_DIR=/mnt/<drive>/backups/handheld-saves bash scripts/install-pc-remote.sh`.
2. **Make the config:** copy `save-backup.conf.example` to `save-backup.conf` and set `PI_TOKEN` to that
   token (and `PI_URL` if the Pi isn't at `192.168.1.3`). Keep this file off GitHub: it holds the token.
3. **Copy both files to the handheld**, into `/run/muos/storage/hook/network_connect/` over SFTP
   (muOS's Web Services) or onto the SD card at `MUOS/hook/network_connect/`. muOS reads `MUOS/hook` from
   the second card if that card has one, otherwise from the first.
4. **On the handheld:** Configuration > General > Advanced > User Init Scripts: on. muOS now runs
   every `.sh` in that folder each time Wi-Fi connects. (Older muOS builds only had a startup `MUOS/init`
   folder, with no Wi-Fi hook; there, run it by hand as in step 5.)
5. **Try it:** connect Wi-Fi, or over SSH run `sh /run/muos/storage/hook/network_connect/save-backup.sh`.
   Its output goes to `MUOS/log/hook.log` on the card when muOS runs it.

To send everything again, delete `.save-backup.sent` next to the script (the Pi skips copies it
already has). To stop, turn User Init Scripts off or delete the two files.

## How it's locked down

- Same gate as the rest of pc-remote: home-network addresses only, and the `X-Token` header.
- The handheld can only write under `<backup folder>/<device>/file/` and `.../state/`: paths with `..`,
  hidden names or control characters are refused, and the folder is never created by the service, so an
  unmounted drive gives an error instead of filling the Pi's SD card.
- Limits: 64 MB a file (`PC_REMOTE_SAVES_MAX_MB`), and it stops while the drive has under 1 GB free
  (`PC_REMOTE_SAVES_MIN_FREE_MB`); both are settings on `pc-remote.service`.
- The script needs `curl` or `wget` on the handheld (muOS's own scripts use `curl`; `wget` is the fallback).
