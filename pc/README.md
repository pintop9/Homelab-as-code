# pc/: switch the dual-boot PC from Telegram (`/pc`)

The PC (GamingPC, `192.168.1.2`) dual-boots Pop!_OS and Windows. The bot on the Pi can see which one
is running and **reboot into the other one**, restart it or shut it down. Turning it on is up to you;
it starts your default OS, and `/pc` switches from there.

## Set up (once per OS)

On **Pop!_OS**, from the repo folder:

```bash
sudo bash pc/install-linux.sh
```

On **Windows**, PowerShell **as Administrator**, from the repo folder:

```powershell
powershell -ExecutionPolicy Bypass -File pc\install-windows.ps1
```

If Hermes uses a non-default WSL distro, pass its name too, for example
`-WslDistro Ubuntu-24.04`.

Both end with a test from the Pi. Then in Telegram: `/pc`. Undo with `--remove` / `-Remove`.

Both use the Hermes SSH key to the Pi (`~/.ssh/hermes_pi_ed25519`; on Windows the one inside WSL) to
set up the Pi side, so run the Hermes installer on that OS first.

## Keep the repos up to date (Pop!_OS and WSL)

Like the Pi's auto-update, but for the PC: every 5 minutes and 2 minutes after boot, `pc/auto-update.sh`
fast-forwards this repo (and any other repo you add) to GitHub's `main`. Each OS has its own copy of the
repo, so set it up once on each, as your normal user (no sudo), from the repo folder. On Windows that's
inside WSL, where Hermes runs:

```bash
bash pc/install-auto-update.sh                # every 5 min (--every 10 for another interval)
bash pc/install-auto-update.sh --add ~/other  # another repo too; --list, --drop ~/other
bash pc/auto-update.sh --status               # what the last check did, and any step left for you
```

- **Only the default branch, only fast-forward.** A repo on another branch, with local commits GitHub
  doesn't have, or that has gone a different way is left alone. Local edits to tracked files block the
  update (nothing is lost); untracked files don't.
- **What it applies by itself** (this repo): a new `hermes-status.py` or Ollama relay (WSL) is copied
  to `~/.local/bin` and its unit restarted, if the Hermes installer put it there. The cluster isn't
  touched: Argo CD already keeps Hermes equal to `main`.
- **What it leaves to you**, because it needs sudo or the installer's questions: changed Hermes
  start-up units, the CI runners' setup (`--refresh`) and `/pc` power control. `--status` lists the
  command to run; `bash pc/auto-update.sh --done` clears the list.
- **Telegram (optional):** put `TELEGRAM_BOT_TOKEN=` and `TELEGRAM_CHAT_ID=` in
  `~/.config/pc-auto-update/env` (`chmod 600`). A failure is sent once (again after 6 hours), and a
  step for you once per update.
- git must fetch without a password (the installer checks; `gh auth login` then `gh auth setup-git`
  fixes it). Inside WSL it runs while WSL is up (`hermes\wsl\keep-wsl-running.ps1` keeps it up).
- In WSL, run it from the folder Hermes uses. If that's the Windows checkout through `/mnt/c`, the same
  update also keeps Windows' copy current, so there's nothing to set up on the Windows side.
- Logs: `journalctl --user -u pc-auto-update -n 50`. Undo: `bash pc/install-auto-update.sh --remove`.

## How it's locked down

| | Pop!_OS | Windows |
|---|---|---|
| SSH server | OpenSSH, port 22 | OpenSSH Server, port **2222** (same address) |
| Firewall | ufw: 22 from the Pi (if ufw is on; an older allow-from-anywhere SSH rule is kept, with a warning) | "PC power (Pi)": 2222 from the Pi only, on every network profile; the default any-address OpenSSH rule is disabled (`-Remove` restores it) |
| What the bot's key can run | only `/usr/local/sbin/pc-power` (forced command) through a sudoers rule for that one program | only `C:\ProgramData\pc-power\pc-power.ps1` (forced command), folder writable by Administrators only |
| Key options | `from="192.168.1.3",restrict` | `from="192.168.1.3",restrict` |

- The bot's private key is made **on the Pi** (`~/.ssh/pc_power_ed25519`) and never leaves it.
- On Windows, `Hermes WSL` starts the configured distro and `Hermes Ollama` starts the Ollama server at system
  startup and user logon, before sign-in. `/pc` shows WSL's state and offers start, restart, and stop
  controls. Keep the PC awake when plugged in if you need the local agent to stay reachable.
- A wedged WSL makes `wsl.exe` hang. `pc-power.ps1` gives each `wsl.exe` call a time limit, reports `WSL <distro> stuck`,
  and start/restart first shut WSL down (`wsl --shutdown`, or end its processes). If even the status call hangs,
  `/pc` still shows the WSL and restart buttons, and Hermes's "offline" messages carry a "Wake Hermes" button.
  After pulling a new `pc-power.ps1`, re-run `pc\install-windows.ps1` so the PC gets it.
- `pc-power` accepts exactly `status`, `wsl-start`, `wsl-stop`, `wsl-restart`, `reboot-linux`,
  `reboot-windows`, `reboot`, `shutdown`; anything
  else is refused (`ERR not allowed`).
- Each OS's SSH host key is pinned on the Pi in `~/.ssh/pc_known_hosts` by its installer, and the bot
  connects with `StrictHostKeyChecking=yes`: no trust-on-first-use, and a reinstalled or different
  machine is refused.

## How "reboot into the other OS" works

It sets the firmware's **one-time** next boot (UEFI `BootNext`), then reboots:

- Pop!_OS → Windows: `efibootmgr -n <Windows Boot Manager>`
- Windows → Pop!_OS: `bcdedit /set {fwbootmgr} bootsequence {<Linux entry>}`

The normal boot order isn't changed, so the next ordinary power-on starts your default OS again. A few
laptops' firmware ignore `BootNext`; then the bot says the PC came back in the wrong OS, and the boot
menu is the fallback.

If Windows finds more than one Linux firmware entry, set the intended one explicitly when installing:

```powershell
powershell -ExecutionPolicy Bypass -File pc\install-windows.ps1 -LinuxBootEntryId '{GUID from bcdedit /enum firmware}'
```

The installer sizes default WSL/minikube memory and CPU limits from the Windows hardware. Existing
minikube limits are saved for the next cluster start; the install does not interrupt a running cluster.
Override the defaults with `-WslMemoryGB`, `-MinikubeCpus`, and `-MinikubeMemory`.

For model options and a candidate to try before changing the default, see [LLM models](MODELS.md).

## Handheld remote: Ansible jobs from the Pi

The Pi runs a small job service, `scripts/pc_remote.py` (port **8790**, home network only, token
required). The handheld app, or any phone on the home Wi-Fi at `http://<pi>:8790`, picks a job from a
fixed list. Each run is posted to the bot's Telegram chat.

| Job | How it reaches the PC |
|---|---|
| Wake | Wake-on-LAN packet from the Pi |
| Status, Lock screen, Sleep, Install updates | Ansible playbooks in [`ansible/`](ansible/) |
| Game night | wakes the PC, boots Windows if Pop!_OS is up, starts Apollo (`ansible/apollo.yml`) |
| Restart, Shut down, Boot the other OS | `/pc`'s own key (`pc-power`) |

Sleep, updates, restart, shut down and boot-the-other-OS need `"confirm": true`; the page asks first.
Updates never restart the PC by themselves: the result says when a restart is needed.

### Set up

1. `/pc` first (above).
2. On the Pi: `sudo bash scripts/install-pc-remote.sh`. It installs Ansible in its own venv, makes the
   Ansible key `~/.ssh/pc_ansible_ed25519`, starts `pc-remote.service` and prints the token.
3. On Windows, PowerShell as Administrator: `powershell -ExecutionPolicy Bypass -File pc\install-ansible-windows.ps1`
   (add `-EnableWakeOnLan` to turn on Wake on Magic Packet for the network card).
   On Pop!_OS: `sudo bash pc/install-ansible-linux.sh`.
4. Turn on Wake-on-LAN in the BIOS. Windows' Fast Startup can stop wake from a full shut down.

Try a job by hand on the Pi: `~/.local/share/pc-remote/bin/pc-remote run status`.
The same service also takes the handheld's game save backups: [handheld/README.md](../handheld/README.md).
Undo: `--remove` / `-Remove` on each installer.

### How it's locked down

- **More access than `/pc`.** The Ansible key isn't locked to one script: on Windows it runs PowerShell as
  your (Administrator) account, on Pop!_OS as a `pc-ansible` user with password-less sudo. It works only
  from the Pi's address (`from=`), host keys are the ones `/pc` pinned, and the private half stays on the Pi.
- **Clients can't send commands.** The service only accepts a job id from its list; addresses outside the
  home network get 403, a wrong `X-Token` gets 401. One job runs at a time.
- sshd's port, its firewall rule (Pi only) and its default shell stay as `/pc` set them (Ansible uses
  `ansible_shell_type: cmd`).
