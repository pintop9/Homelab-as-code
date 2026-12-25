# 🍓 pi/: files for the Pi itself

What's in this folder, and how to use the Pi's network shares. To rebuild a Pi from a fresh SD card,
see [Rebuild a Pi from scratch](../README.md#-rebuild-a-pi-from-scratch-pi-recovery-setupsh) in the
main README.

| File | What it's for |
|------|---------------|
| [`config/smb.conf`](config/smb.conf) | Samba config for the shares below (the recovery script writes the same config to `/etc/samba/smb.conf`) |
| [`scripts/fix-plex-mergerfs.sh`](scripts/fix-plex-mergerfs.sh) | Fixes Plex or qBittorrent not seeing files in the mergerfs pools |
| [`index.html`](index.html) | An interactive page about the recovery setup |

Each section below is a short summary. Click **▸ Details** to expand it.

## 🗂️ Samba shares

The Pi shows up on the network as **PISERVER**, with six shares. Only the `pi` user can open them.

| Share | Path on the Pi |
|-------|----------------|
| `HDD` | `/mnt/HDD` |
| `DualSSD` | `/mnt/DualSSD` |
| `Samsung_SSD` | `/mnt/Samsung_SSD` |
| `Crucial_SSD` | `/mnt/Crucial_SSD` |
| `Movies` | `/storage/movies` |
| `Shows` | `/storage/shows` |

After a fresh install, set the Samba password once: `sudo smbpasswd -a pi`.

<details>
<summary><b>Connect from Windows, macOS or Linux</b></summary>

- **Windows:** type `\\PISERVER` (or `\\` and the Pi's IP) in the File Explorer address bar.
- **macOS:** Finder → Go → Connect to Server (⌘K) → `smb://PISERVER`.
- **Linux:**

```bash
sudo mount -t cifs //PISERVER/HDD /mnt/piserver-hdd \
  -o username=pi,uid=1000,gid=1000,iocharset=utf8      # asks for the password
```

To mount it at every boot, add a line to `/etc/fstab` and keep the password in a root-only
credentials file (`credentials=/root/.smb-piserver`) rather than in fstab itself.

</details>

<details>
<summary><b>Useful Samba commands and fixes</b></summary>

```bash
testparm /etc/samba/smb.conf         # check the config
sudo pdbedit -L                      # list Samba users
sudo smbpasswd pi                 # change the password
systemctl status smbd nmbd           # are both services running?
sudo smbstatus                       # who is connected
sudo systemctl restart smbd nmbd     # after a config change
```

| Problem | Fix |
|---------|-----|
| Can't see PISERVER on the network | `systemctl status smbd nmbd`: both must be running |
| Sign-in fails | Reset the password: `sudo smbpasswd -a pi` |
| Mac can't open a share | `vfs objects = catia fruit streams_xattr` must be in `[global]` |
| Linux can't mount | Install `cifs-utils` |

</details>

## 🧩 Plex doesn't show a new download

The file is on the Pi but Plex never lists it, even after a library scan. Usually Plex or qBittorrent
started before the mergerfs pools were mounted. `fix-plex-mergerfs.sh` checks for this and fixes it.

<details>
<summary><b>Details</b></summary>

Docker bind mounts are a snapshot of what was mounted when the container started. If Plex or
qBittorrent start before the pool is mounted, or the pool is remounted while they run, they keep
looking at the empty folder underneath. qBittorrent can then write downloads to the SD card *under*
the pool, where the host can't see them.

```bash
sudo bash pi/scripts/fix-plex-mergerfs.sh                    # check only, changes nothing
sudo bash pi/scripts/fix-plex-mergerfs.sh --apply            # fix boot order, recreate plex + qbittorrent
sudo bash pi/scripts/fix-plex-mergerfs.sh --apply --recover  # …and move hidden downloads into the pools
```

With `--apply` it makes Docker wait for the pools at boot (not when they are automounts: an app that opens one
too early then waits by itself), adds `allow_other` to the pool's fstab
entry if it's missing (after a backup), and recreates the two containers. Settings by environment
variable: `POOLS`, `REPO`, `PLEX_DIR`, `QBIT_DIR`.

</details>

## 📲 Weekly report on Telegram

`scripts/pi-weekly-maintenance.sh` can send you a Telegram message after each run. Its settings go in
`/etc/default/pi-weekly-maintenance`, not in the script.

<details>
<summary><b>Set it up</b></summary>

1. In Telegram, message **@BotFather**, send `/newbot`, pick a name and a username ending in `bot`.
   It replies with the bot token.
2. Send any message to the new bot, then get your chat ID on the Pi:

   ```bash
   curl "https://api.telegram.org/botTOKEN/getUpdates" | jq '.result[0].message.chat.id'
   ```

3. Make the settings file, owned by root and writable only by root (a local edit to the script
   would block the auto-update):

   ```bash
   sudo install -m 600 -o root -g root /dev/null /etc/default/pi-weekly-maintenance
   sudo nano /etc/default/pi-weekly-maintenance
   ```

   ```bash
   ENABLE_TELEGRAM=true
   TELEGRAM_BOT_TOKEN="..."
   TELEGRAM_CHAT_ID="..."
   ```

4. Test it: `cd ~/homelab-as-code && sudo bash scripts/pi-weekly-maintenance.sh`. A message should arrive
   within seconds. If not, check the token with `curl "https://api.telegram.org/botTOKEN/getMe"`.

</details>

## 💾 Drives and Python

The recovery script mounts four NTFS drives by UUID and makes a Python venv for the bot.

<details>
<summary><b>Details</b></summary>

- **Drives:** `/mnt/HDD`, `/mnt/Crucial_SSD`, `/mnt/DualSSD` and `/mnt/Samsung_SSD`, using the
  kernel's `ntfs3` driver (`ntfs-3g` is installed as a fallback), with `nofail` so a missing drive
  doesn't stop the boot. The UUIDs are in `DRIVE_ENTRIES` in `scripts/pi-recovery-setup.sh`; check
  yours with `lsblk -f`.
- **Python:** the system `python3`, with a venv at `/home/pi/venv`. The script adds the alias
  `activate-venv` to `.bashrc`.
- **AI:** the Pi doesn't run a model itself. Hermes and the Coder run on the LAN PC (see
  [hermes/README.md](../hermes/README.md)).

</details>
