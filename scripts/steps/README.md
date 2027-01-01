# Root steps after your tap

Some merges need a step as root on the Pi, or on a PC: root in WSL, Administrator on Windows, or root
on Omarchy. The PCs are the gaming PC (`gaming`: Windows with its WSL, and Omarchy) and NpuLaptop
(`pad`: Windows with its WSL).
The bot asks (`/steps`, section 24 of `scripts/gsbot/README.md`), you tap ▶️ Run, and a small
runner runs that one step.

## Pieces

| File | What it does |
|---|---|
| `steps.tsv` | The only steps that can run. One row each: id, host, which changed files ask for it, time limit, command, title, undo. Host is `pi`, `env`, `wsl`, `windows`, `linux` or `manual`; a PC host can name one PC (`wsl@pad`). |
| `pi_step_run.py` | The root runner. systemd starts it per connection on `/run/pi-steps.sock` (owner `$OWNER`, mode 0600). |
| `../install-pi-steps.sh` | Installs it once: `sudo bash scripts/install-pi-steps.sh` (`--status`, `--remove`). |
| `../gsbot/rootsteps.py` | The bot side: the cards, the Run button, the asks after each deploy. |
| `pc_step_run.py` | The PC's checker and runner, as root in WSL or on Omarchy (a copy in `/usr/local/lib/pc-steps`). |
| `../../pc/pc-step.ps1` | On Windows, the only thing that PC's bot key can start. Runs Windows steps. |
| `../../pc/install-pc-steps.ps1` | Sets up a PC's Windows and WSL once, as Administrator: `-Name gaming` or `-Name pad` (`-Status`, `-Remove`). |
| `../../pc/install-pc-steps.sh` | Sets up Omarchy once: `sudo bash pc/install-pc-steps.sh --name gaming` (`--status`, `--remove`). |

## Installers a merge changed

A merge that changes `scripts/install-*.sh` or `scripts/ci/install-*.sh` is asked about after the
deploy even when the file has no row: the card runs `sudo bash <file>` with no flags, read from the
merged commit (never from an open PR). A file that has a row runs only as that row, with its flags
(`install-pi-runner.sh --refresh`, for example). `NEVER_FILES` in `pi_step_run.py` are never run
this way: `install-pc-remote.sh` (prints a token) and the gate sign-in installers (need the keyboard).

## Who can change what runs

All four pieces, and every `install*.sh`, are owner-merge only (ai-review gate PROTECTED), so a PR
can't add a step or change an installer and merge by itself. Scripts those scripts call (helpers,
timers they install) are reviewed like any other code, so the card warns when a step's script
changed since its last run.

## What the runner checks before it runs anything

A request is one line: `run <id> <commit sha>`. The runner:

1. reads `steps.tsv` from that commit with `git show`, never from the working copy (a `file-…` id
   must name an installer that is in the repo at that commit);
2. refuses unless the checkout's HEAD is that commit and no tracked file has local edits
   (untracked files such as `.env` are fine);
3. allows only these command shapes: a repo `.sh` (bash) or `.py` (python3) with fixed flags,
   `systemctl restart <unit>`, `systemctl daemon-reload`. `env` rows are never run;
4. runs git with safe flags, so the repo's own git config can't run anything as root;
5. waits for a running `pi-deploy.sh` (up to 15 minutes), runs one step at a time, gives it no
   input, and stops it at its time limit.

Output goes back to the bot with anything secret-looking hidden. The full log is
`/var/log/pi-steps/<time>-<id>.log` (root only), and every request gets a line in
`/var/log/pi-steps/audit.log`.

## Steps you run yourself on the Pi

`install-pi-steps.sh` also adds `/etc/sudoers.d/pi-steps-by-hand`: a `Defaults` line for the owner's
account only, so sudo logs that account's commands with their exit codes to
`/var/log/pi-steps-by-hand.log` (only the owner and root can read it, rotated monthly). It gives no right to run anything.
The bot (`note_hand_runs` in `rootsteps.py`) matches those lines to the rows' exact commands and marks
the step done or failed. The record only changes what a card says: it can't start a step, and a Run
still goes through every check above.

## PC steps (host `wsl`, `windows` or `linux`)

Each PC has its own key on the Pi for each OS (`~/.ssh/pc_steps_<pc>_<windows|linux>_ed25519`), its
host key pinned as `pcsteps-<pc>-<os>` in `~/.ssh/pc_known_hosts`, and a line in
`~/.ssh/pc_steps_hosts` (`<pc> <windows|linux> <ip> <port> <user> <mac> <broadcast>`), both written by
that PC's setup. A step for any PC gets one card per PC set up for it; `wsl@pad` asks on NpuLaptop only.
The bot sends the same `run <id> <commit>` over SSH with that PC's key, which can start only
`C:\ProgramData\pc-steps\pc-step.ps1` (Windows) or `sudo -n /usr/local/sbin/pc-step` (Omarchy: the
key is on a locked system user `pcsteps`, never yours, whose sudoers rule allows that one program),
and only from the Pi. Either way `pc_step_run.py` runs as root in
WSL or on Omarchy and:

1. finds the commit in the PC's checkout (if it's behind, runs `pc/auto-update.sh` once as you);
2. refuses unless the checkout is on `main`, its HEAD is on GitHub's main and no tracked file has
   local edits;
3. reads the row from `steps.tsv` at HEAD; refuses if that row or its script changed since the
   commit the card showed;
4. allows only a row for this install (`wsl`/`windows` in WSL, `linux` on Omarchy) that is for any
   PC or names this one (`PC=` in `/etc/pc-steps.conf`);
5. allows only a repo `.sh`/`.py` (wsl, linux) or `.ps1` (windows) with fixed flags.

No PC step runs from the repo folder, since you can write it (a program running as you could swap
the script just before it runs as root). The runner reads the script, and any files its
`# pc-steps-needs:` line names (like the refresh steps' runner files), as root from the commit the
card showed, checking each git object against its hash. A `wsl` or `linux` step then runs as root
from a copy in `/var/log/pc-steps/run/` (root only, deleted after). A `windows` step never goes
through WSL, since any Windows program can be root there (`wsl -u root`): the bot sends it to
`pc-step.ps1` on stdin, built from the Pi's own copy of the repo at that commit (`STEP <id> <pc>`,
`FILE <path> <sha256> <base64>` lines, `WINDOWS <minutes> <commit> <script> <args>`, `END`). `pc-step.ps1` writes them into
`C:\ProgramData\pc-steps\run\` (Administrators only), checks each one and runs the script from there as
Administrator, with no input and a time limit. Logs: `/var/log/pc-steps` in WSL and
`C:\ProgramData\pc-steps\logs`; `/var/log/pc-steps` on Omarchy. Installers that a merge changes
(`file-…`) are asked about on the Pi only.

If the PC is off, ▶️ Run wakes it (Wake-on-LAN, from its line) and waits up to 30 min. If it is in
the other OS, the card says so and runs nothing.

## Every PC script needs a row

A PR that changes a PC installer (`pc/**/install*.sh|ps1`, `hermes/**/install*.sh|ps1`,
`hermes/wsl/*.ps1`) must give it a row whose `when` matches it, or
`scripts/tests/test_pc_steps.py` fails. Either a step row (its command is that script, with fixed
flags) or a `manual` row: a script a tap can't run (it restarts SSH, needs a token or the keyboard,
or runs as you) gets a 🖐 card that says what to run and where, with a Done button. Manual rows are
never run.

## Adding a step

A `wsl` step that needs more files than a `# pc-steps-needs:` line may name (8) can write them out itself, each object
checked against its hash, the way `hermes/wsl/setup_step.py` does: it never runs anything from the checkout either.

Add a row to `steps.tsv` and merge it. The next deploy that changes a file matching its `when` asks
you. Add the script to PROTECTED in `.github/scripts/ai-review-gate.sh` in the same PR:
`scripts/tests/test_pi_steps.py` checks every row parses, its command is allowed and its script is
owner-merge only.

The bot's user can already reach root through docker, so this adds no new power to that account.
It means the steps that need root run the same checked way each time, only after your tap.
