# Root steps after your tap

Some merges need a step as root on the Pi. The bot asks (`/steps`, section 24 of
`scripts/gsbot/README.md`), you tap ▶️ Run, and a small root service runs that one step.

## Pieces

| File | What it does |
|---|---|
| `steps.tsv` | The only steps that can run. One row each: id, host, which changed files ask for it, time limit, command, title, undo. |
| `pi_step_run.py` | The root runner. systemd starts it per connection on `/run/pi-steps.sock` (owner `$OWNER`, mode 0600). |
| `../install-pi-steps.sh` | Installs it once: `sudo bash scripts/install-pi-steps.sh` (`--status`, `--remove`). |
| `../gsbot/rootsteps.py` | The bot side: the cards, the Run button, the asks after each deploy. |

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

## Adding a step

Add a row to `steps.tsv` and merge it. The next deploy that changes a file matching its `when` asks
you. Add the script to PROTECTED in `.github/scripts/ai-review-gate.sh` in the same PR:
`scripts/tests/test_pi_steps.py` checks every row parses, its command is allowed and its script is
owner-merge only.

The bot's user can already reach root through docker, so this adds no new power to that account.
It means the steps that need root run the same checked way each time, only after your tap.
