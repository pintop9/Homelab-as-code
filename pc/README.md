# pc/: switch the dual-boot PC from Telegram (`/pc`)

The PC (GamingPC, `192.168.1.2`) dual-boots Omarchy and Windows. The bot on the Pi can see which one
is running and **reboot into the other one**, restart it or shut it down. Turning it on is up to you;
it starts your default OS, and `/pc` switches from there.

## Set up (once per OS)

On **Omarchy**, from the repo folder:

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

## Keep the repos up to date (Omarchy, WSL and Windows)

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

### A copy that Windows itself uses

A repo that Windows uses directly (NpuLaptop's) gets the same updates from the
Task Scheduler task "Repo auto-update" (`pc\auto-update.ps1`, the same rules as above: default branch,
fast-forward only, local edits and commits kept). Once, in a normal PowerShell (no Administrator), from
the repo folder:

```powershell
powershell -ExecutionPolicy Bypass -File pc\install-auto-update.ps1                # every 5 min and at logon (-Every 10)
powershell -ExecutionPolicy Bypass -File pc\install-auto-update.ps1 -Add C:\other  # another repo too; -List, -Drop C:\other
powershell -ExecutionPolicy Bypass -File pc\auto-update.ps1 -Status                # what the last check did, steps left for you
```

- It runs as you, hidden, while you're signed in, and catches up after the PC was off or asleep.
- Steps that need an Administrator PowerShell (`keep-wsl-running.ps1`, `/pc` power control) are listed, never run; `pc\auto-update.ps1 -Done` clears the list.
- Telegram (optional): `TELEGRAM_BOT_TOKEN=` and `TELEGRAM_CHAT_ID=` in `%LOCALAPPDATA%\pc-auto-update\env`.
- One side per copy: a WSL copy under `/mnt/c` is the same folder as the Windows one, so set up only one
  of `pc/install-auto-update.sh` (in WSL) and `pc\install-auto-update.ps1` (in Windows) for it.
- Undo: `pc\install-auto-update.ps1 -Remove`. Tests: `pc/tests/auto-update.tests.ps1` (CI: ps1-check.yml).

## Remove the old NPU agent (NpuLaptop)

NpuLaptop used to run a small backup Hermes (Phi-4-mini on its NPU). It's retired, and one script cleans it off, in an
Administrator PowerShell from the repo folder:

```powershell
powershell -ExecutionPolicy Bypass -File pc\remove-npu-agent.ps1 -List   # only shows what it found
powershell -ExecutionPolicy Bypass -File pc\remove-npu-agent.ps1         # shows it, asks, then removes it
```

It takes away the two "NPU agent" tasks, the model server and its firewall rules, `%USERPROFILE%\hermes-npu` (10-14 GB)
and, in WSL, the minikube cluster with kagent. The CI runners, Docker, the repo's auto-update and `/steps` stay; if only
the agent's task kept the runners' WSL running, "Hermes WSL" takes over first. It ends with one command for the Pi, which
takes the agent's SSH key off it. Nothing in the shared `kagent-db` is touched.
Tests: `pc/tests/remove-npu-agent.tests.ps1` (CI: ps1-check.yml) and `scripts/tests/test_remove_npu_agent.py`.

## How it's locked down

| | Omarchy | Windows |
|---|---|---|
| SSH server | OpenSSH, port 22 | OpenSSH Server, port **2222** (same address) |
| Firewall | ufw: 22 from the Pi (if ufw is on; an older allow-from-anywhere SSH rule is kept, with a warning) | "PC power (Pi)": 2222 from the Pi only, on every network profile; the default any-address OpenSSH rule is disabled (`-Remove` restores it) |
| What the bot's key can run | only `/usr/local/sbin/pc-power` (forced command) through a sudoers rule for that one program | only `C:\ProgramData\pc-power\pc-power.ps1` (forced command), folder writable by Administrators only |
| Key options | `from="192.168.1.3",restrict` | `from="192.168.1.3",restrict` |

- The bot's private key is made **on the Pi** (`~/.ssh/pc_power_ed25519`) and never leaves it.
- On Windows, the TV subtitles' key (only after `install-subs-windows.ps1`, see below) runs only `C:\ProgramData\ssh\rec-subs.cmd`, into WSL.
- On Windows, `Hermes WSL` starts the configured distro and `Hermes Ollama` starts the Ollama server at system
  startup and user logon, before sign-in. `/pc` shows WSL's state and offers start, restart, and stop
  controls. Keep the PC awake when plugged in if you need the local agent to stay reachable.
- On Windows, `Whisper for WhatsApp` runs the Whisper server for the WhatsApp bot's voice notes and its `!teach` voice, at startup and logon.
  Set up and removed with `pc\whisper\install-whisper.ps1` (pc/whisper/).
- On Omarchy, the same server runs as the user unit `whisper-server` (at boot, at the lowest priority).
  Set up and removed with `bash pc/whisper/install-whisper.sh` (pc/whisper/).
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

- Omarchy → Windows: `efibootmgr -n <Windows Boot Manager>`
- Windows → Omarchy: `bcdedit /set {fwbootmgr} bootsequence {<Linux entry>}`

The normal boot order isn't changed, so the next ordinary power-on starts your default OS again. A few
laptops' firmware ignore `BootNext`; then the bot says the PC came back in the wrong OS, and the boot
menu is the fallback.

Windows picks Omarchy's Limine entry (by its `limine_x64.efi` path, or an `Omarchy`/`Limine` description).
A loader that Pop!_OS or Ubuntu left in the firmware list is never picked: its root disk is gone, so it
stops at an initramfs prompt. A saved `-LinuxBootEntryId` that points at such a loader gives way to the one
Omarchy entry. The bot's reply names the entry it set (`next boot: Limine {…}`).

If Windows finds more than one Omarchy firmware entry, set the intended one explicitly when installing:

```powershell
powershell -ExecutionPolicy Bypass -File pc\install-windows.ps1 -LinuxBootEntryId '{GUID from bcdedit /enum firmware}'
```

The installer sizes default WSL/minikube memory and CPU limits from the Windows hardware. Existing
minikube limits are saved for the next cluster start; the install does not interrupt a running cluster.
Override the defaults with `-WslMemoryGB`, `-MinikubeCpus`, and `-MinikubeMemory`.

For model options and a candidate to try before changing the default, see [LLM models](MODELS.md).

## Admin steps after your tap (`/steps`)

Some merges need a step on a PC as root in WSL (re-registering the CI runners, finishing Hermes' WSL setup), as Administrator on
Windows (keep-wsl-running) or as root on Omarchy. The bot asks with one card per PC after the Pi
deploys; ▶️ Run sends it there. It works on both PCs: the gaming PC (`gaming`) and NpuLaptop (`pad`).
Set up once per PC. Windows: PowerShell as Administrator in the WSL copy's repo folder:

```powershell
powershell -ExecutionPolicy Bypass -File pc\install-pc-steps.ps1 -Name gaming  # or -Name pad; safe to re-run
powershell -ExecutionPolicy Bypass -File pc\install-pc-steps.ps1 -Status       # what's installed, last runs
powershell -ExecutionPolicy Bypass -File pc\install-pc-steps.ps1 -Remove       # undo
```

Omarchy on the gaming PC, from the repo folder:

```bash
sudo bash pc/install-pc-steps.sh --name gaming   # --status, --remove
```

- Each PC gets its own key on the Pi for each OS (`~/.ssh/pc_steps_<pc>_<windows|linux>_ed25519`). On
  Windows, in `administrators_authorized_keys`, it is locked to `C:\ProgramData\pc-steps\pc-step.ps1`;
  on Omarchy it goes to a locked system user `pcsteps` (no password, no login of yours), locked to
  `sudo -n /usr/local/sbin/pc-step` (a sudoers rule for that one program). Your own account gets no new
  sudo rights. Only from the Pi's address, with no shell, forwarding or terminal. On the gaming PC it
  reuses `/pc`'s sshd and port; NpuLaptop doesn't need `/pc`. The setup also writes the PC's address,
  port and Wake-on-LAN details to `~/.ssh/pc_steps_hosts` on the Pi and pins its host key as
  `pcsteps-<pc>-<os>`, so Windows and Omarchy on the same address never clash.
- A PC script that a tap can't run (`install-windows.ps1` restarts sshd, Hermes' installers need you)
  has a `manual` row: its card says what to run and where, with ✅ Done.
- `pc-step.ps1` asks root in WSL (`/usr/local/lib/pc-steps/pc_step_run.py`, a root-owned copy) to
  check the step: a `wsl` or `windows` row of `scripts/steps/steps.tsv` on main, for any PC or this
  one, with the checkout on
  main, on GitHub and with no local edits. A WSL step runs there as root; a Windows step comes back
  as one repo `.ps1` with fixed flags, which `pc-step.ps1` runs with a time limit.
- If the PC is off, ▶️ Run wakes it and waits up to 30 min. In the other OS it runs nothing.
- Logs: `C:\ProgramData\pc-steps\logs`, `/var/log/pc-steps` in WSL and on Omarchy, one line per run in each `audit.log`.
- After a merge changes `pc-step.ps1`, the installer or the runners, the bot asks to re-run the
  installer (steps `win-pc-steps-refresh`, `linux-pc-steps-refresh`; they only copy the runner files).
  `pc\install-windows.ps1` is never a step: it restarts sshd.

## English TV subtitles in Windows too

The bot makes the English subtitles for recordings on this PC (`/tvsubs`, [`scripts/gsbot/README.md`](../scripts/gsbot/README.md)).
In Omarchy that needs nothing more. For Windows, once, in PowerShell as Administrator from the repo folder, after `/pc`'s setup:

```powershell
powershell -ExecutionPolicy Bypass -File pc\install-subs-windows.ps1            # safe to re-run
powershell -ExecutionPolicy Bypass -File pc\install-subs-windows.ps1 -Remove    # undo
```

<details>
<summary><b>Details</b></summary>

- **Where it runs:** in WSL (Debian), with the same scripts as in Omarchy, sent along by the Pi for each recording. The
  installer adds ffmpeg, rsync and Claude Code there if they're missing, and asks you to sign in to Claude if you aren't.
- **Nothing new listens or starts:** it uses `/pc`'s OpenSSH server, port and firewall rule, and the "Hermes WSL" task that keeps
  WSL running (made if it isn't there, started if it's stopped).
- **The key:** made on the Pi (`~/.ssh/recsubs_windows_ed25519`), accepted only from the Pi's address and only for
  `C:\ProgramData\ssh\rec-subs.cmd`, which goes into WSL. In there it can run commands as your user, like the Pi's key for Omarchy;
  a program in WSL can also start Windows programs, so this trusts the Pi with the PC.
- **It tests itself:** a file goes from the Pi to WSL and back, and work has to go on after the connection closes. Only then does
  the bot start using Windows (`~/.ssh/recsubs_windows` on the Pi; delete that file to stop it).
- **Sleep:** Windows may put the PC to sleep while the work runs. It waits then and goes on when the PC is awake; the
  installer says so when sleep is on for the charger.

</details>

## Handheld remote: Ansible jobs from the Pi

The Pi runs a small job service, `scripts/pc_remote.py` (port **8790**, home network only, token
required). The handheld app, or any phone on the home Wi-Fi at `http://<pi>:8790`, picks a job from a
fixed list. Each run is posted to the bot's Telegram chat.

| Job | How it reaches the PC |
|---|---|
| Wake | Wake-on-LAN packet from the Pi |
| Status, Lock screen, Sleep, Install updates | Ansible playbooks in [`ansible/`](ansible/) |
| WSL status, Restart WSL, Stop WSL | Ansible playbook `ansible/wsl.yml` (Windows only; refused while Omarchy is up) |
| Game night | wakes the PC, boots Windows if Omarchy is up, starts Apollo (`ansible/apollo.yml`) |
| Restart, Shut down, Boot the other OS | `/pc`'s own key (`pc-power`) |

Sleep, WSL restart/stop, updates, restart, shut down and boot-the-other-OS need `"confirm": true`; the
page asks first. The WSL jobs run only on Windows (Hermes runs in WSL there); while the PC is in
Omarchy they answer with an error instead of rebooting anything. WSL stop and restart go through the
`Hermes WSL` task, which starts WSL again within 5 minutes; restart waits until it is up.
Updates never restart the PC by themselves: the result says when a restart is needed.

### Set up

1. `/pc` first (above).
2. On the Pi: `sudo bash scripts/install-pc-remote.sh`. It installs Ansible in its own venv, makes the
   Ansible key `~/.ssh/pc_ansible_ed25519`, starts `pc-remote.service` and prints the token.
3. On Windows, PowerShell as Administrator: `powershell -ExecutionPolicy Bypass -File pc\install-ansible-windows.ps1`
   (add `-EnableWakeOnLan` to turn on Wake on Magic Packet for the network card).
   On Omarchy: `sudo bash pc/install-ansible-linux.sh`.
4. Turn on Wake-on-LAN in the BIOS. Windows' Fast Startup can stop wake from a full shut down.

Try a job by hand on the Pi: `~/.local/share/pc-remote/bin/pc-remote run status`.
The same service also takes the handheld's game save backups: [handheld/README.md](../handheld/README.md).
Undo: `--remove` / `-Remove` on each installer.

### How it's locked down

- **More access than `/pc`.** The Ansible key isn't locked to one script: on Windows it runs PowerShell as
  your (Administrator) account, on Omarchy as a `pc-ansible` user with password-less sudo. It works only
  from the Pi's address (`from=`), host keys are the ones `/pc` pinned, and the private half stays on the Pi.
- **Clients can't send commands.** The service only accepts a job id from its list; addresses outside the
  home network get 403, a wrong `X-Token` gets 401. One job runs at a time.
- sshd's port, its firewall rule (Pi only) and its default shell stay as `/pc` set them (Ansible uses
  `ansible_shell_type: cmd`).
