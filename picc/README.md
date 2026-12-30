# 🖥️ picc: Pi Command Center

One terminal screen for everything running on the Pi: health, Docker containers, systemd services,
scheduled jobs (systemd timers and cron), open ports, Pi-hole and storage. Run it on the Pi, or on
your PC (WSL), where it drives the Pi over SSH and tells you what's wrong when the Pi is down.
Keyboard or mouse.

Press **Enter** on any row to see what you can do with it: start, stop, restart, live logs, run a
job now, pause or resume a schedule. **Every action asks first** and shows the exact command it will
run. Want a screen that can't change anything? `picc --read-only`.

Each section below is a short summary. Click **▸ Details** to expand it.

## Install (once, on the Pi)

```bash
cd ~/homelab-as-code          # wherever the repo lives
picc/install.sh          # makes ~/.local/share/picc/venv and the `picc` command
picc                     # start it
```

- Try it anywhere with made-up data first: `picc --demo`.
- No sudo needed (only if `python3-venv` is missing, the installer installs it).
- `picc` runs the code from the repo, so merges to `main` update it with the normal auto-deploy.
  Re-run `picc/install.sh` only when `picc/requirements.txt` changes.
- Drive health (SMART) needs root. If your user's sudo asks for a password, run this once on the Pi:
  `picc/install.sh --smart` (or tap it in the bot's `/steps`). It asks for your password, then lets your user run only picc's read-only
  `smartctl` commands on `/dev/sdX` and NVMe drives without one (`/etc/sudoers.d/picc-smart`), and
  installs `smartmontools` if it's missing. Works the same when picc runs on the PC over SSH.
- Remove: `picc/install.sh --uninstall` (also removes that rule).

## On the PC, when the Pi needs help (WSL)

`picc/install.sh --pi pi@192.168.1.20` in WSL, then `picc` shows the Pi over SSH, with a "Pi down" screen when it doesn't answer.

<details>
<summary><b>Details</b></summary>

Run picc in WSL on your Windows PC and it shows the Pi over SSH: every tab and every action, the
same as on the Pi.

```bash
cd ~/homelab-as-code                              # the repo, cloned in WSL
picc/install.sh --pi pi@192.168.1.20         # your Pi's user@address; asks the Pi's password once
picc                                         # now shows the Pi
```

`--pi` saves the address in `~/.config/picc/picc.env`, makes an SSH key if the PC has none and
copies it to the Pi. After that: `picc` shows the Pi, `picc --pi other@host` another one, and
`picc --local` this PC. One SSH connection stays open in the background, so refreshes stay fast.

**When the Pi doesn't answer**, picc doesn't just fail: it checks from the PC whether the Pi
answers ping, whether SSH is open and accepts your key, whether Pi-hole answers DNS, and whether
the Pi-hole page, Jellyfin and Plex answer. Then it says what that means and what to do (check the
power light, power-cycle it, copy your key, point the router's DNS to 1.1.1.1 meanwhile…). It
checks again every 10 seconds and opens the normal screen by itself when the Pi is back.

Actions that need sudo work over SSH when your Pi user has passwordless sudo (the default `pi`
user does). picc can't type a sudo password over SSH; it says so instead.

**The other way round: a Windows PC from the Pi.** `picc --pi user@hermes` (or `user@npulaptop`)
shows a Windows PC's WSL: its containers, services, ports and disks. picc notices that OpenSSH landed
in Windows' `cmd` and sends every read to `wsl --exec sh -s` on stdin instead, so `cmd` never
parses it. The distro is WSL's default, or the `-d <name>` of a `RemoteCommand wsl ...` line in
`~/.ssh/config`. Such a line (handy for logging in straight to WSL, like the `hermes-wsl` alias)
no longer blocks picc: it ignores `RemoteCommand` and `RequestTTY`. `PICC_WSL=<distro>` forces it.
WSL's own mounts (kernel headers image, drivers, `/init`) are left out of Disks.

</details>

## Keys

`1`–`7` switch tabs, `Enter` shows actions, `l` live logs, `/` search, `?` help.

<details>
<summary><b>Details</b></summary>

| Key | What it does |
|-----|--------------|
| `1` … `7` | Overview, Containers, Services, Scheduled, Listeners, Pi-hole, Storage (or click the tab) |
| `↑` `↓` | move through a list; the bottom pane shows details and recent logs for the row |
| `Enter` | what you can do with the row (or click a highlighted row again). On the Overview: jump to the item |
| Mouse drag | select text in tables, logs and dialogs; `Ctrl+C` copies the selection |
| `l` | live logs for the row (`docker logs -f` / `journalctl -f`); opens at the latest lines, scroll up to pause and inspect history, `Space` follows latest, `Esc` closes |
| `/` | search the current list (`Esc` stops searching) |
| `a` | Services and Scheduled: show everything, including the system's own services and jobs |
| `]` | Pi-hole and Storage: next list |
| `f` `d` `x` | Storage: biggest files, biggest folders (of the highlighted drive or folder), safe clean-ups |
| Browse | Storage: `Enter` on a drive browses it. `Enter` opens a folder, `Backspace`/`←` goes up, `Space` selects (several), `m` menu (also by click), `Del` deletes what's selected |
| `b` `c` `n` | Pi-hole: block a domain, check why a domain is (or isn't) blocked, add a blocklist |
| `g` `p` | Pi-hole: update gravity (live output), pause ad blocking for 5 minutes / turn it back on |
| `r` | refresh now (it also refreshes every 5 s; change with `picc --refresh 10`) |
| `?` | help |
| `q` | quit |

The bottom bar only lists keys that do something on the tab you're on; the tab numbers are already
in the tab bar at the top.

Colours: green ● working, yellow ◐ starting, restarting or paused, red ✖ broken, grey ○ stopped on
purpose or not yours.

</details>

## Actions, and how careful picc is

Every action asks first. Critical ones say what breaks; dangerous ones need the name typed.

<details>
<summary><b>Details</b></summary>

| Row | Actions |
|-----|---------|
| Container | Restart, Stop / Start, Live logs |
| Service | Restart, Stop / Start, Clear the failed state, Live logs |
| Timer | Run now, Pause / Resume the schedule (`systemctl disable/enable --now`), Live logs |
| Cron job | Run now (in the background, as its user); Pause / Resume for lines in your or root's crontab |
| Port | Go to the container or service that owns it |

Three levels of care:

- **Normal:** a question with the exact command. **Cancel** is focused, so Enter alone does nothing.
- **Critical** (yellow): also says what stops working while it's down. Pi-hole (DNS for the whole
  house), Gluetun (qBittorrent, Jackett and FlareSolverr use its network), cloudflared (Jellyfin from
  outside), gsbot (the Telegram bot), pausing `pi-github-webhook` (merges stop reaching the Pi), and
  restarting Docker, SSH or the network.
- **Dangerous** (red): stopping Docker, containerd, SSH or the network. You type the name to confirm,
  because it can stop everything or cut off the connection you're using. Deleting a file shows its
  full path and asks you to type `confirm`; multi-file deletion lists every path.

Pausing a cron line comments it out with `#picc-paused# `, so Resume can put it back exactly. Lines in
`/etc/crontab`, `/etc/cron.d` and `/etc/cron.daily` etc. belong to packages and aren't edited.

Everything picc runs is written to `~/.local/state/picc/actions.log` with the time and result.

</details>

## What each tab shows

Overview, Containers, Services, Scheduled, Listeners, Pi-hole and Storage: what each shows and what you can do there.

<details>
<summary><b>Details</b></summary>

- **Overview:** CPU, memory, temperature, up time, every disk (including `/mnt/HDD` and the `/storage`
  pools), a **Needs attention** list (unhealthy or crashing containers, failed services and jobs, disks
  over 80 %, heat, memory), and a summary.
- **Containers:** every container from `docker ps -a`, grouped by the `pi.group` label, with CPU,
  memory, published ports, and the last log lines of the selected one. Problems sort to the top.
- **Services:** systemd services. By default it shows yours (unit files in `/etc/systemd/system`, like
  `gsbot`, `pi-github-webhook`, `offsite-sync`), failed ones, and the ones the stack depends on (Docker,
  SSH, cron, networking). `a` shows all of them.
- **Scheduled:** systemd timers (with plain-English schedules, next and last run) and cron jobs from
  your crontab, root's crontab, `/etc/crontab`, `/etc/cron.d` and `/etc/cron.{hourly,daily,…}`.
- **Listeners:** open TCP/UDP ports, what they are, which container or service owns them, and whether
  the whole network or only the Pi itself can reach them. A program that listens on several addresses
  (Samba's `nmbd` does, once per network and per Docker bridge) is one row; its details list every address.
- **First load:** each tab shows as soon as its own data is in ("Loading…" until then), so the slowest
  read doesn't hold up the whole screen. `docker stats` (CPU and memory per container) runs in the
  background every third refresh and never holds up a refresh; its numbers appear from the next one.
- **Pi-hole:** whether ad blocking is on, queries and % blocked, and three lists: **Blocklists**
  (status, domains, last download; switch off/on, remove, add), **Your domains** (your own blocked
  entries; remove or switch off) and **Top blocked** (highlight one to see which list blocks it).
  The Overview warns when blocking is off, a list fails to download, or gravity is over 8 days old.

- **Storage:** every drive, partition and mergerfs pool: what it is (SD card, USB HDD and model, pool
  of N folders), size, used, free and inodes. Highlight one for drive health (SMART: pass/fail,
  temperature, hours, bad sectors; if it says it needs root, run `picc/install.sh --smart` once on the Pi) or, for a pool, how
  full each folder in it is. `f` lists the files over 100 MB, `d` the biggest folders two levels
  down; both run with `nice`/`ionice` so Plex and downloads don't stutter. On a big file: scan its
  folder, or delete it (dangerous: you see the full path and type `confirm`; system files and
  `/mnt/HDD/appdata` are never offered). **Browse** a drive folder by folder, with sizes; select several
  files and folders (`Space`, or Select in the `m` menu) and delete them together: one confirmation
  lists every path and the total size; type `confirm` to proceed. Drives, pools and the folders a pool is made of are
  never offered. `x` offers safe clean-ups with the space each frees: unused Docker images, the
  system log down to 200 MB, apt's download cache.

### Pi-hole: the allowlist is read-only

picc shows your allowed domains (marked 🔒) but never adds, changes or removes one. This is enforced
at the lowest level: `pihole.py`'s `api_call` refuses every write that isn't to `/domains/deny/…`,
`/lists?type=block` or `/dns/blocking`, and refuses bodies that would move an entry between lists.
It checks again right before anything runs. Change allowed domains in Pi-hole's admin page.

How picc talks to Pi-hole, with nothing to set up: it runs a small script inside the container
(`docker exec pihole sh -c …`) that logs in to Pi-hole v6's API with the CLI password Pi-hole keeps
in `/etc/pihole/cli_pw`, makes the calls and logs out. No password is stored or shown. If your
Pi-hole runs elsewhere, copy `picc/pihole.env.example` to `picc/pihole.env` (git-ignored).

</details>

## When the Pi is busy

Slow reads keep the last good data and retry. `picc --timeout 30` for more time.

<details>
<summary><b>Details</b></summary>

Each read may take up to 20 s (`picc --timeout 30` for more; `docker stats` gets at least 30 s). If a
read runs out of time, its tab keeps the last good data and says how old it is, then tries again on
the next refresh. Scheduled jobs come from `systemctl list-timers --output=json` (exact timestamps);
older systemd versions without JSON fall back to the text table.

</details>

## Permissions

Runs as your user. Needs the `docker` group; root-only changes go through `sudo -n`.

<details>
<summary><b>Details</b></summary>

picc runs as your normal user:

- **Docker:** your user must be in the `docker` group (`scripts/install-auto-update.sh` already does
  this). Container actions don't need sudo. If you're not in the group, the Containers tab says so
  and how to fix it.
- **Services, timers and root's crontab** need root to change: picc runs those through `sudo -n`. If
  sudo wants a password, picc steps aside, lets sudo ask for it in the terminal, then runs the action.
- **Reading** root's crontab and every port's owner also needs root. With passwordless sudo (the
  default `pi` user has it), picc uses `sudo -n` for three reads: `crontab -l`, `ss -tulpnH`, and `smartctl` for drive health.
  Without it, those show what your user can see, and nothing breaks. Ports still get named: picc reads
  each socket's user from `/proc/net` and the running programs from `ps`, and names the program when
  only one fits (Samba, avahi and cloudflared, for example). The details say when it was worked out this way.

</details>

## How it's built

One file per job (source, actions, parsers, pihole, storage, remote, app, demo) plus tests.

<details>
<summary><b>Details</b></summary>

| File | Role |
|------|------|
| `source.py` | `LiveSource`: runs shell commands through a `Runner` (reads in parallel; actions you confirmed) |
| `actions.py` | which actions each row gets, their commands, and how careful each one is |
| `parsers.py` | pure functions that turn command output into the dataclasses in `model.py` |
| `pihole.py` | Pi-hole v6 API through the container, its parsing, and the allowlist guard |
| `storage.py` | drives, pools, SMART, big files and folders, clean-up sizes |
| `remote.py` | PC mode: the SSH runner (Windows targets through WSL) and the "Pi down" checks |
| `app.py` | the Textual screen |
| `demo.py` | made-up data shaped like the real Pi, for `--demo` and tests |
| `tests/` | parser and action tests with sample output, and headless screen tests |

Every read is a shell command string, so the PC version (step 4) can run the same commands over SSH.

Tests: `python3 -m unittest discover -s picc/tests -t .` from the repo root (CI runs them on every PR
that touches `picc/`).

</details>

## Plan

All five steps are done: dashboard, actions, Pi-hole, storage and PC backup mode.

<details>
<summary><b>Details</b></summary>

1. ✅ Look-only dashboard.
2. ✅ Actions with guard rails: start, stop, restart and live logs; run now, pause and resume
   for jobs. Every action asks first; critical ones say what breaks, dangerous ones need the name typed.
3. ✅ Pi-hole tab: blocklists (add, remove, switch on/off, update gravity), block a domain,
   "why is this blocked?", top blocked domains, pause blocking. The allowlist is read-only.
4. ✅ Storage tab: drives and pools in depth, drive health, biggest files and folders, clean-ups.
5. ✅ PC backup mode (this): run picc in WSL on the PC and control the Pi over SSH; a "Pi down"
   screen when it doesn't answer (ping, SSH, DNS on port 53, web pages) with next steps; installer
   and docs polish.

</details>
